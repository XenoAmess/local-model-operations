import asyncio
from hashlib import sha256
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch
import zipfile

from fastapi.testclient import TestClient
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from model_registry import select_job
from queued_llm import execute_llm_job
from serve_unified_models import create_app
from video_queue import OMNI, REFINER, QueueConflict, QueueStore
from video_gpu_scheduler import Scheduler


class UnifiedModelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = QueueStore(Path(self.temp.name))
        self.store.initialize()
        self.store.set_state(phase="idle")

    def tearDown(self):
        self.temp.cleanup()

    def test_protection_and_safe_release(self):
        a = {"id": "omni", "model": OMNI, "created": 2, "priority": 0}
        b = {"id": "qwen", "model": "qwen38-coder", "created": 1, "priority": 1000}
        self.assertEqual(select_job([a, b], OMNI, 10, 3600, now=3609), a)
        self.assertEqual(select_job([a, b], OMNI, 10, 3600, now=3610), b)
        self.assertEqual(select_job([b], OMNI, 10, 3600, now=11), b)
        self.assertEqual(select_job([a, b], OMNI, None, 3600, now=9000), a)

    def test_preferences_and_dependency(self):
        parent = self.store.enqueue(OMNI, {"size": "832x480"})
        dependent = self.store.enqueue(REFINER, {"size": "3840x2160"}, dependency=parent["id"])
        self.store.set_state(phase="idle", active_model=REFINER, model_ready_at=time.time())
        with TestClient(create_app(self.store)) as client:
            prefs = client.get("/v1/queue/preferences").json()
            self.assertEqual(prefs["default_seconds"], 3600)
            self.assertEqual(client.put("/v1/queue/preferences", json={
                "default_seconds": 3600, "models": {OMNI: 600}}).status_code, 200)
            self.assertEqual(client.put("/v1/queue/preferences", json={
                "default_seconds": 3600, "models": {"unknown": 5}}).status_code, 422)
            snap = self.store.snapshot()
            self.assertEqual(snap["queued"][0]["id"], parent["id"])
            self.assertEqual(snap["waiting_for_source"][0]["id"], dependent["id"])
            self.assertIn("cuda-compute", {entry["id"] for entry in client.get("/v1/models").json()["data"]})

    def test_compute_submission_and_terminal_provider_cost(self):
        payload = {"program": "vector_add", "a": [1, 2], "b": [4, -3], "priority": 5}
        app = create_app(self.store, bifrost="http://bifrost-test")
        with patch("serve_unified_models.WORKER_PYTHON", Path(sys.executable)), TestClient(app) as client:
            async def bifrost_post(url, *, json, headers, timeout):
                self.assertEqual(url, "http://bifrost-test/v1/videos")
                self.assertEqual(headers["x-bf-passthrough-extra-params"], "true")
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://provider") as provider:
                    result = await provider.post("/v1/videos", json=json)
                self.assertEqual(result.status_code, 202)
                data = result.json()
                data["id"] += ":openai"
                return httpx.Response(200, json=data)

            with patch.object(app.state.client, "post", side_effect=bifrost_post):
                uri = "/v1/compute/jobs"
                headers = {"Idempotency-Key": "test-one"}
                first = client.post(uri, json=payload, headers=headers)
                self.assertEqual(first.status_code, 202)
                task = first.json()
                self.assertEqual(task["kind"], "cuda_compute")
                self.assertEqual(task["size_class"], "small")
                self.assertTrue(task["allow_llm_parallel"])
                self.assertEqual(task["priority"], 5)
                self.assertEqual(client.post(uri, json=payload, headers=headers).json()["id"], task["id"])
                self.assertEqual(client.post(uri, json=dict(payload, program="shell")).status_code, 422)
                self.assertEqual(client.post(uri, json=dict(payload, b=[1])).status_code, 422)
                self.assertEqual(client.post(uri, json={"program": "matrix_multiply", "size": 10240,
                                                         "allow_llm_parallel": True}).status_code, 422)
            task_id = task["id"]
            self.assertEqual(client.get(task["result_url"]).status_code, 409)
            job = self.store.get(task_id)
            self.store.claim([task_id], "test.service")
            folder = Path(job["directory"])
            (folder / "result.json").write_text('{"values":[5,-1]}')
            (folder / "result-meta.json").write_text('{"metering":{"amount":0.001}}')
            self.store.change(task_id, "completed", only_running=True)
            self.assertEqual(client.get(task["result_url"]).json()["values"], [5, -1])
            retrieve = client.get("/v1/videos/" + task_id).json()
            self.assertEqual(retrieve["usage"]["cost"]["total_cost"], 0.001)
            retry = client.post("/v1/videos", json={"model": "cuda-compute", "compute": payload,
                                                     "compute_idempotency_key": "test-one"})
            self.assertEqual(retry.json()["id"], task_id)
            self.assertNotIn("usage", retry.json())

    def test_cuda_backfill_runs_only_small_jobs_during_llm_inference(self):
        async def scenario():
            model = "qwen38-coder"
            llm = self.store.enqueue(model, {"task_kind": "llm"})
            small = self.store.enqueue("cuda-compute", {"task_kind": "cuda_compute", "program": "vector_add"})
            private = self.store.enqueue("cuda-compute", {"task_kind": "cuda_compute", "program": "vector_add",
                                                         "allow_llm_parallel": False})
            large = self.store.enqueue("cuda-compute", {"task_kind": "cuda_compute", "program": "matrix_multiply"})
            scheduler = Scheduler(self.store)
            scheduler.model, scheduler.ready_at = model, time.time()
            scheduler.llm_worker = self.store.models[model]["worker_unit"]
            ready = self.store.ready()
            cohort = self.store.load_selected([job for job in ready if job["id"] == llm["id"]])
            ran = asyncio.Event()

            async def llm_job(*args):
                await asyncio.wait_for(ran.wait(), 5)
                self.store.change(llm["id"], "completed", only_running=True)

            async def compute_job(job, *, shared_stop):
                self.assertEqual(self.store.job_status(llm["id"]), "in_progress")
                self.assertEqual(job["id"], small["id"])
                self.store.claim([job["id"]], "cuda-test.service", job["_queue_revision"])
                self.store.change(job["id"], "completed", only_running=True)
                ran.set()

            with (patch.object(scheduler, "start_llm", new_callable=AsyncMock),
                  patch.object(scheduler, "compute_headroom", new_callable=AsyncMock, return_value=True),
                  patch.object(scheduler, "execute_compute", side_effect=compute_job),
                  patch("video_gpu_scheduler.execute_llm_job", side_effect=llm_job)):
                await scheduler.execute_llm(cohort, self.store.models[model])
            self.assertEqual(self.store.job_status(small["id"]), "completed")
            self.assertEqual(self.store.job_status(private["id"]), "queued")
            self.assertEqual(self.store.job_status(large["id"]), "queued")

        asyncio.run(scenario())

    def test_bitset_filter_validates_before_enqueue_and_uses_small_queue(self):
        payload = {"program": "bitset_filter_v1", "width": 32, "a": [0, 2**32 - 1], "b": [1, 2**31]}
        with patch("serve_unified_models.WORKER_PYTHON", Path(sys.executable)), TestClient(create_app(self.store)) as client:
            for changes in ({"width": 31}, {"width": True}, {"width": 0}, {"width": 33},
                            {"a": [False, 0]}, {"a": [1.0, 0]}, {"a": [1, -1]}, {"a": [1, 2**32]},
                            {"a": [], "b": []}, {"b": [0]}, {"require_subset": "true"},
                            {"max_intersection_popcount": None}, {"max_intersection_popcount": 33},
                            {"min_intersection_popcount": 2, "max_intersection_popcount": 1}):
                with self.subTest(changes=changes):
                    self.assertEqual(client.post("/v1/compute/jobs", json=payload | changes).status_code, 422)
            self.assertIsNone(self.store.ready_small_compute())
            base = {"model": "cuda-compute", "compute": payload, "compute_idempotency_key": "bitset"}
            first = client.post("/v1/videos", json=base)
            self.assertEqual(first.status_code, 202)
            job_id = first.json()["id"]
            explicit = payload | {"min_intersection_popcount": 0, "max_intersection_popcount": 32,
                                  "require_subset": False}
            second = client.post("/v1/videos", json=base | {"compute": explicit})
            self.assertEqual(second.json()["id"], job_id)
            self.assertEqual(self.store.ready_small_compute()["id"], job_id)

    def test_bitset_filter_defaults_to_width_and_rejects_oversize_batch(self):
        from pydantic import ValidationError
        from cuda_compute import COMPUTE_REQUEST, MAX_ELEMENTS
        payload = {"program": "bitset_filter_v1", "width": 13, "a": [8191], "b": [0]}
        self.assertEqual(COMPUTE_REQUEST.validate_python(payload).max_intersection_popcount, 13)
        with self.assertRaises(ValidationError):
            COMPUTE_REQUEST.validate_python(payload | {"a": [0] * (MAX_ELEMENTS + 1)})

    def test_idempotency_and_metering(self):
        payload = {"task_kind": "blender_review", "params": {"samples": 32}}
        first = self.store.enqueue("blender-review", payload, idempotency_key="one")
        self.assertEqual(first["id"], self.store.enqueue("blender-review", payload, idempotency_key="one")["id"])
        with self.assertRaises(QueueConflict):
            self.store.enqueue("blender-review", dict(payload, params={"samples": 33}), idempotency_key="one")
        self.assertFalse(self.store.claim_metering(first["id"], "bifrost_image"))
        self.store.claim([first["id"]], "test.service")
        self.store.change(first["id"], "completed", only_running=True)
        self.assertTrue(self.store.claim_metering(first["id"], "bifrost_image"))
        self.assertFalse(self.store.claim_metering(first["id"], "bifrost_image"))
        self.assertEqual(self.store.public(self.store.get(first["id"]))["kind"], "blender_review")

    def test_public_video_status_keeps_bifrost_id_and_reads_queue(self):
        job = self.store.enqueue(OMNI, {"size": "832x480", "seconds": 5})
        public_id = job["id"] + ":openai"
        with TestClient(create_app(self.store, bifrost="http://127.0.0.1:1")) as client:
            response = client.get("/ingress/videos/" + public_id)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["id"], public_id)
            self.assertEqual(response.json()["status"], "queued")
            self.store.change(job["id"], "cancelled")
            response = client.get("/ingress/videos/" + public_id)
            self.assertEqual(response.json()["status"], "failed")

    def test_sha_upload_and_archive_validation(self):
        def zip_with(entry):
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w") as archive:
                archive.writestr("manifest.json", '{"forms": {}}')
                archive.writestr(entry, b"fixture")
            return stream.getvalue()

        with TestClient(create_app(self.store)) as client:
            good = zip_with("assets/a.blend")
            uri = "/v1/render/assets/" + sha256(good).hexdigest()
            headers = {"Content-Type": "application/zip"}
            self.assertEqual(client.put(uri, content=good, headers=headers).status_code, 201)
            self.assertEqual(client.put(uri, content=good, headers=headers).status_code, 200)
            self.assertEqual(client.put(uri, content=b"wrong", headers=headers).status_code, 422)
            bad = zip_with("../escape.blend")
            self.assertEqual(client.put("/v1/render/assets/" + sha256(bad).hexdigest(),
                                        content=bad, headers=headers).status_code, 422)

    def test_llm_stream_spool_preserves_tool_chunks(self):
        async def scenario():
            chunk = b'data: {"choices":[{"delta":{"tool_calls":[{"index":0}]} }]}\n\ndata: [DONE]\n\n'
            data = {"model": "qwen38-coder", "stream": True, "tools": [{"type": "function"}]}
            job = self.store.enqueue("qwen38-coder", {"task_kind": "llm", "operation": "chat/completions", "body": data})
            self.store.claim([job["id"]], "test.service")

            async def native(request):
                self.assertEqual(json.loads(request.content), data)
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=chunk)

            async with httpx.AsyncClient(transport=httpx.MockTransport(native)) as client:
                await execute_llm_job(self.store, job, "http://test", client, asyncio.Event())
            self.assertEqual(self.store.get(job["id"])["status"], "completed")
            self.assertEqual((Path(job["directory"]) / "response.sse").read_bytes(), chunk)
        asyncio.run(scenario())

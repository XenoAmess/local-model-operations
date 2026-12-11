#!/usr/bin/env python3
"""Run a server-registered CUDA program inside the GPU job cgroup."""
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "llm-lab/scripts"))
from resource_guard import require_isolation


def process_vram_bytes():
    stats = subprocess.run(["nvidia-smi", "--id=0", "--query-compute-apps=pid,used_memory",
                            "--format=csv,noheader,nounits"], text=True, capture_output=True,
                           check=True, timeout=5).stdout
    for line in stats.splitlines():
        pid, used_mib = line.split(",")
        if int(pid) == os.getpid():
            return int(used_mib) * 1024**2
    raise RuntimeError("CUDA worker memory usage is unavailable")


def main(folder):
    require_isolation()
    from cuda_compute import COMPUTE_REQUEST, SMALL_ALLOCATOR_BYTES, SMALL_VRAM_BYTES, VectorAdd
    import torch

    payload = json.loads((folder / "request.json").read_text())
    payload.pop("task_kind")
    job = COMPUTE_REQUEST.validate_python(payload)
    device = torch.device("cuda:0")
    with torch.inference_mode():
        if isinstance(job, VectorAdd):
            props = torch.cuda.get_device_properties(device)
            torch.cuda.set_per_process_memory_fraction(SMALL_ALLOCATOR_BYTES / props.total_memory, device)
            a = torch.tensor(job.a, dtype=torch.float32, device=device)
            b = torch.tensor(job.b, dtype=torch.float32, device=device)
            output = torch.add(a, b)
            values = output.cpu().tolist()
            used = process_vram_bytes()
            if used >= SMALL_VRAM_BYTES:
                raise RuntimeError("Small CUDA program exceeded its VRAM class")
            details = {"count": len(values), "values": values, "observed_vram_bytes": used}
        else:
            generator = torch.Generator(device=device).manual_seed(job.seed)
            a = torch.rand((job.size, job.size), generator=generator, dtype=torch.float32, device=device)
            b = torch.rand((job.size, job.size), generator=generator, dtype=torch.float32, device=device)
            result = torch.mm(a, b)
            details = {"size": job.size, "seed": job.seed, "checksum": result.sum(dtype=torch.float64).item(),
                       "observed_vram_bytes": process_vram_bytes()}
    result = {"program": job.program, "dtype": "float32", "device": torch.cuda.get_device_name(device)} | details
    temporary = folder / "result.tmp"
    temporary.write_text(json.dumps(result, allow_nan=False) + "\n")
    temporary.replace(folder / "result.json")


if __name__ == "__main__":
    main(Path(sys.argv[1]))

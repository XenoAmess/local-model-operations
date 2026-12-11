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


def bitset_filter(torch, job, device):
    # Nonnegative int64 holds the entire uint32 range and all intermediate sums.
    a = torch.tensor(job.a, dtype=torch.int64, device=device)
    b = torch.tensor(job.b, dtype=torch.int64, device=device)
    intersection = a & b
    # Sum bit counts in adjacent pairs, nibbles, then bytes and wider lanes.
    counts = intersection - ((intersection >> 1) & 0x55555555)
    counts = (counts & 0x33333333) + ((counts >> 2) & 0x33333333)
    counts = (counts + (counts >> 4)) & 0x0F0F0F0F
    counts = counts + (counts >> 8)
    counts = (counts + (counts >> 16)) & 0x3F
    accepted = (counts >= job.min_intersection_popcount) & (counts <= job.max_intersection_popcount)
    if job.require_subset:
        accepted &= intersection == a
    return {"input_count": len(job.a), "accepted_indices": accepted.nonzero(as_tuple=True)[0].cpu().tolist()}


def main(folder):
    require_isolation()
    from cuda_compute import COMPUTE_REQUEST, PROGRAM_CLASSES, SMALL_ALLOCATOR_BYTES, SMALL_VRAM_BYTES
    from cuda_compute import VectorAdd, BitsetFilterV1
    import torch

    payload = json.loads((folder / "request.json").read_text())
    payload.pop("task_kind")
    job = COMPUTE_REQUEST.validate_python(payload)
    device = torch.device("cuda:0")
    small = PROGRAM_CLASSES[job.program] == "small"
    dtype = "uint32" if isinstance(job, BitsetFilterV1) else "float32"
    with torch.inference_mode():
        if small:
            props = torch.cuda.get_device_properties(device)
            torch.cuda.set_per_process_memory_fraction(SMALL_ALLOCATOR_BYTES / props.total_memory, device)
        if isinstance(job, VectorAdd):
            a = torch.tensor(job.a, dtype=torch.float32, device=device)
            b = torch.tensor(job.b, dtype=torch.float32, device=device)
            output = torch.add(a, b)
            values = output.cpu().tolist()
            details = {"count": len(values), "values": values}
        elif isinstance(job, BitsetFilterV1):
            details = bitset_filter(torch, job, device)
        else:
            generator = torch.Generator(device=device).manual_seed(job.seed)
            a = torch.rand((job.size, job.size), generator=generator, dtype=torch.float32, device=device)
            b = torch.rand((job.size, job.size), generator=generator, dtype=torch.float32, device=device)
            result = torch.mm(a, b)
            details = {"size": job.size, "seed": job.seed, "checksum": result.sum(dtype=torch.float64).item()}
        used = process_vram_bytes()
        if small and used >= SMALL_VRAM_BYTES:
            raise RuntimeError("Small CUDA program exceeded its VRAM class")
    result = {"program": job.program, "dtype": dtype, "device": torch.cuda.get_device_name(device),
              "observed_vram_bytes": used} | details
    temporary = folder / "result.tmp"
    temporary.write_text(json.dumps(result, allow_nan=False) + "\n")
    temporary.replace(folder / "result.json")


if __name__ == "__main__":
    main(Path(sys.argv[1]))

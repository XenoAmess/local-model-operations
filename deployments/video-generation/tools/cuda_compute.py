"""Request schema, resource classes and metering for registered CUDA programs."""
import json
from typing import Annotated, Literal

from pydantic import BaseModel, Field, TypeAdapter, model_validator

from model_registry import ROOT

MODEL = "cuda-compute"
KIND = "cuda_compute"
WORKER_PYTHON = ROOT / "FastVideo/.venv/bin/python"
MAX_ELEMENTS = 65_536
MAX_REQUEST_BYTES = 4 * 1024**2
RUNTIME_SECONDS = 120
SMALL_ALLOCATOR_BYTES = 256 * 1024**2
SMALL_VRAM_BYTES = 1_000_000_000
LLM_HEADROOM_MIB = 2048
PROGRAM_CLASSES = {"vector_add": "small", "matrix_multiply": "large"}

Scalar = Annotated[float, Field(strict=True, ge=-1e20, le=1e20, allow_inf_nan=False)]
Vector = Annotated[list[Scalar], Field(min_length=1, max_length=MAX_ELEMENTS)]


class JobRequest(BaseModel):
    model_config = {"extra": "forbid"}
    priority: int = Field(default=0, ge=-1000, le=1000, strict=True)


class VectorAdd(JobRequest):
    program: Literal["vector_add"]
    a: Vector
    b: Vector
    allow_llm_parallel: Annotated[bool, Field(strict=True)] = True

    @model_validator(mode="after")
    def validate_lengths(self):
        if len(self.a) != len(self.b):
            raise ValueError("a and b must have the same length")
        return self


class MatrixMultiply(JobRequest):
    program: Literal["matrix_multiply"]
    size: int = Field(ge=10_240, le=16_384, strict=True)
    seed: int = Field(default=0, ge=0, le=2**32 - 1, strict=True)
    allow_llm_parallel: Literal[False] = False


COMPUTE_REQUEST = TypeAdapter(Annotated[VectorAdd | MatrixMultiply, Field(discriminator="program")])


def llm_shareable(payload):
    return PROGRAM_CLASSES.get(payload.get("program")) == "small" and payload.get("allow_llm_parallel", True) is True


def hourly_rate():
    config = json.loads((ROOT / "deployment/bifrost/market-pricing.json").read_text())
    return float(config[KIND]["usd_per_gpu_hour"])


def metering(seconds, rate, *, shared):
    basis = "gpu_shared_worker_seconds" if shared else "gpu_reserved_seconds"
    return {"currency": "USD", "basis": basis, "seconds": round(seconds, 6),
            "usd_per_gpu_hour": rate, "amount": round(seconds * rate / 3600, 8)}

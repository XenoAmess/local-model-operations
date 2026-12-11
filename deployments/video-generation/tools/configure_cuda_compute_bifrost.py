#!/usr/bin/env python3
"""Add the CUDA compute model to the existing local Bifrost provider key."""
import argparse
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from model_registry import ROOT

DEFAULT = ROOT / "llm-lab/deployment/bifrost-lan/data/config.json"


def configure(path):
    path = path.resolve(strict=True)
    data = json.loads(path.read_text())
    provider = data["providers"]["openai"]
    if (data.get("source_of_truth") != "config.json"
            or provider.get("network_config", {}).get("base_url", "").rstrip("/") != "http://127.0.0.1:8006"
            or provider.get("openai_config", {}).get("video_generation_json") is not True):
        raise ValueError("Expected the local JSON provider at 127.0.0.1:8006 with config.json as source of truth")
    eligible = [key["models"] for key in provider["keys"] if "blender-review" in key.get("models", [])]
    if not eligible:
        raise ValueError("No local provider key allows blender-review")
    changed = False
    for models in eligible:
        if "cuda-compute" not in models:
            models.append("cuda-compute")
            changed = True
    if not changed:
        return False
    with NamedTemporaryFile(mode="w", dir=path.parent, prefix=".cuda-bifrost-", delete=False) as stream:
        replacement = Path(stream.name)
        try:
            json.dump(data, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            replacement.replace(path)
        finally:
            replacement.unlink(missing_ok=True)
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT)
    print("CUDA compute enabled" if configure(parser.parse_args().config) else "CUDA compute already enabled")

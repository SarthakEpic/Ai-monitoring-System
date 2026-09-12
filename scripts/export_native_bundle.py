"""Export the v3 artifact's native head as a signed-bundle candidate.

Produces the `native_linear_v1` pair consumed by src/NativeFeatureEngine.cpp:

- <output>.model   binary: magic NLV1, uint32 count, mean/scale/weights
                   (float64 little-endian), bias, calibration code + params.
- <output>.manifest key=value lines validated by NativeModelBundleValidator:
                   model_id, model_file, model_sha256, feature_schema_hash,
                   feature_count, format, thresholds, calibration.

The 20-feature subset and the schema hash are computed from the same
NATIVE_FEATURE_NAMES list the trainer stores in the artifact; the C++ golden
test pins the hash constant to this file's output.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
from pathlib import Path
from typing import Dict

ARTIFACT_VERSION = "ai_model_v3"


def feature_schema_hash(names) -> str:
    return hashlib.sha256(json.dumps(list(names), separators=(",", ":")).encode("utf-8")).hexdigest()


def export(artifact_path: str, output_stem: str, model_id: str | None = None) -> Dict[str, str]:
    import joblib

    artifact = joblib.load(artifact_path)
    if not (isinstance(artifact, dict) and artifact.get("artifact_version") == ARTIFACT_VERSION):
        raise ValueError(f"{artifact_path} is not an {ARTIFACT_VERSION} artifact")
    native = artifact.get("metadata", {}).get("native_head", {})
    if not native or not native.get("weights"):
        raise ValueError("artifact has no native head; train with the v3 pipeline first")

    names = list(native["feature_names"])
    mean = [float(value) for value in native["scaler_mean"]]
    scale = [float(value) for value in native["scaler_scale"]]
    weights = [float(value) for value in native["weights"]]
    if not (len(names) == len(mean) == len(scale) == len(weights)):
        raise ValueError("native head arrays are misaligned")
    bias = float(native["bias"])
    calibration = native.get("calibration", {"method": "identity", "parameters": {}})
    method = str(calibration.get("method", "identity"))
    parameters = dict(calibration.get("parameters", {}))
    method_code = {"identity": 0, "temperature": 1, "sigmoid": 2}[method]
    param1 = float(parameters.get("temperature", parameters.get("a", 0.0)))
    param2 = float(parameters.get("b", 0.0))

    metadata = artifact.get("metadata", {})
    cpu_th = int(metadata.get("event_definition", {}).get("cpu_enter", 80))
    mem_th = int(metadata.get("event_definition", {}).get("mem_enter", 85))
    disk_th = 10

    model_path = Path(output_stem + ".model")
    payload = b"NLV1"
    payload += struct.pack("<I", len(names))
    for value in mean:
        payload += struct.pack("<d", value)
    for value in scale:
        payload += struct.pack("<d", value)
    for value in weights:
        payload += struct.pack("<d", value)
    payload += struct.pack("<d", bias)
    payload += struct.pack("<B", method_code)
    payload += struct.pack("<d", param1)
    payload += struct.pack("<d", param2)
    model_path.write_bytes(payload)

    schema_hash = feature_schema_hash(names)
    model_sha = hashlib.sha256(model_path.read_bytes()).hexdigest()
    manifest_path = Path(output_stem + ".manifest")
    lines = [
        f"model_id={model_id or Path(artifact_path).stem}",
        f"model_file={model_path.name}",
        f"model_sha256={model_sha}",
        f"feature_schema_hash={schema_hash}",
        f"feature_count={len(names)}",
        "format=native_linear_v1",
        f"cpu_threshold={cpu_th}",
        f"mem_threshold={mem_th}",
        f"disk_threshold={disk_th}",
        f"calibration_method={method}",
        f"calibration_param1={param1!r}",
        f"calibration_param2={param2!r}",
        "feature_names=" + ",".join(names),
    ]
    manifest_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {
        "model": str(model_path),
        "manifest": str(manifest_path),
        "feature_schema_hash": schema_hash,
        "feature_count": str(len(names)),
        "model_sha256": model_sha,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--artifact", required=True, help="ai_model_v3.joblib path")
    parser.add_argument("--output", required=True, help="Output stem; writes <output>.model and <output>.manifest")
    parser.add_argument("--model-id", default=None)
    args = parser.parse_args()

    result = export(args.artifact, args.output, args.model_id)
    for key, value in result.items():
        print(f"{key}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

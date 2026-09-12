"""Generate the deterministic golden fixture for NativeFeatureEngineTests.

Writes tests/golden/native_golden.model (NLV1 binary) and
tests/golden/native_golden.fixture (flat key=value lines: the runtime packet
series, thresholds, calibration, and the exact features + probability the
C++ engine must reproduce).  The model is a fixed synthetic linear head, so
the fixture never changes unless the format itself changes.
"""

from __future__ import annotations

import math
import struct
from pathlib import Path

FEATURE_NAMES = [
    "cpu_last", "cpu_mean", "cpu_max", "cpu_std",
    "mem_last", "mem_mean", "mem_max",
    "disk_last", "disk_min",
    "net_last", "net_max",
    "process_last", "process_max",
    "top_cpu_last", "top_cpu_max",
    "top_mem_last", "top_mem_max",
    "input_latency_last",
    "io_last",
    "cpu_breach_count",
]

WINDOW = 32
CPU_TH, MEM_TH, DISK_TH = 80, 85, 10


def _series(base: float, amplitude: float, seed: float) -> list[float]:
    return [base + amplitude * math.sin(seed + index * 0.37) for index in range(WINDOW)]


def build() -> dict:
    cpu = _series(45.0, 42.0, 0.1)          # crosses 80 near its peak
    mem = _series(78.0, 9.0, 1.3)
    disk = _series(22.0, 3.0, 2.2)
    net = _series(400.0, 380.0, 0.7)
    process = _series(150.0, 12.0, 3.1)
    top_cpu = _series(18.0, 25.0, 4.4)
    top_mem = _series(210.0, 60.0, 5.2)
    input_latency = _series(3.0, 2.5, 6.1)
    io = _series(900.0, 700.0, 7.3)

    mean = {
        "cpu": sum(cpu) / len(cpu), "mem": sum(mem) / len(mem),
    }
    std = {
        "cpu": math.sqrt(sum((v - mean["cpu"]) ** 2 for v in cpu) / len(cpu)),
    }

    features = [
        cpu[-1], mean["cpu"], max(cpu), std["cpu"],
        mem[-1], mean["mem"], max(mem),
        disk[-1], min(disk),
        net[-1], max(net),
        process[-1], max(process),
        top_cpu[-1], max(top_cpu),
        top_mem[-1], max(top_mem),
        input_latency[-1],
        io[-1],
        float(sum(1 for v in cpu if v >= CPU_TH)),
    ]

    # Fixed synthetic weights: deterministic and reproducible forever.
    weights = [0.04, 0.01, 0.06, -0.02, 0.05, 0.02, 0.07, -0.03, -0.08,
               0.001, 0.0005, 0.002, 0.001, 0.02, 0.03, 0.001, 0.0004,
               0.05, 0.0002, 0.12]
    bias = -8.0
    scale = [max(1.0, abs(value) * 0.5) for value in features]
    scale = [10.0] * len(features)
    scale[17] = 5.0
    scale[18] = 800.0
    scale[10] = 500.0

    logit = bias + sum(w * (f - 0.0) / s for w, f, s in zip(weights, features, scale))
    probability = 1.0 / (1.0 + math.exp(-logit))
    # temperature calibration T=1.35
    temperature = 1.35
    calibrated = 1.0 / (1.0 + math.exp(-math.log(probability / (1.0 - probability)) / temperature))

    scaler_mean = [0.0] * len(features)
    return {
        "series": {
            "cpu_history": cpu, "mem_history": mem, "disk_history": disk,
            "net_history": net, "process_history": process,
            "top_process_cpu_history": top_cpu, "top_process_mem_history": top_mem,
            "input_latency_history": input_latency, "io_history": io,
        },
        "thresholds": [CPU_TH, MEM_TH, DISK_TH],
        "weights": weights, "bias": bias, "scale": scale, "scaler_mean": scaler_mean,
        "temperature": temperature,
        "features": features,
        "probability": calibrated,
    }


def main() -> int:
    golden_dir = Path("tests/golden")
    golden_dir.mkdir(parents=True, exist_ok=True)
    data = build()

    payload = b"NLV1" + struct.pack("<I", len(FEATURE_NAMES))
    for value in data["scaler_mean"]:
        payload += struct.pack("<d", value)
    for value in data["scale"]:
        payload += struct.pack("<d", value)
    for value in data["weights"]:
        payload += struct.pack("<d", value)
    payload += struct.pack("<d", data["bias"])
    payload += struct.pack("<B", 1)
    payload += struct.pack("<d", data["temperature"])
    payload += struct.pack("<d", 0.0)
    (golden_dir / "native_golden.model").write_bytes(payload)

    lines = [f"feature_schema_hash={__import__('hashlib').sha256(__import__('json').dumps(FEATURE_NAMES, separators=(',', ':')).encode()).hexdigest()}"]
    for name, values in data["series"].items():
        lines.append(f"{name}=" + ",".join(f"{value:.10f}" for value in values))
    lines.append(f"cpu_threshold={CPU_TH}")
    lines.append(f"mem_threshold={MEM_TH}")
    lines.append(f"disk_threshold={DISK_TH}")
    lines.append("expected_features=" + ",".join(f"{value:.10f}" for value in data["features"]))
    lines.append(f"expected_probability={data['probability']:.12f}")
    (golden_dir / "native_golden.fixture").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {golden_dir}/native_golden.model and .fixture (p={data['probability']:.6f})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

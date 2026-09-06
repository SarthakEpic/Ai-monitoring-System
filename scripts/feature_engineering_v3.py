"""Versioned feature engineering shared by v3 training and serving.

`build_features_v3` emits the legacy 71 features (block 0, parity-tested
against scripts/model_features.py) followed by a robust normalized block.
Keeping one canonical implementation for train and serve removes train/serve
skew; `LEGACY_FEATURE_COUNT` lets tests assert byte-level parity.
"""

from __future__ import annotations

from typing import Dict, List, Sequence, Tuple

import numpy as np

WINDOW = 8
DEFAULT_CPU_TH = 80
DEFAULT_MEM_TH = 85
DEFAULT_DISK_TH = 10

SERIES_NAMES = ["cpu", "mem", "disk", "net", "process", "top_cpu", "top_mem"]
STAT_NAMES = ["last", "mean", "std", "min", "max", "delta", "slope", "range"]
ROBUST_STAT_NAMES = ["robust_z", "ewma", "ewma_delta", "q10", "q90", "iqr"]

FEATURE_NAMES_V3: List[str] = (
    [f"{series}_{stat}" for series in SERIES_NAMES for stat in STAT_NAMES]
    + [
        "cpu_mem_gap",
        "mem_disk_gap",
        "cpu_disk_gap",
        "disk_pressure",
        "memory_pressure",
        "cpu_pressure",
        "net_spike",
        "process_growth",
        "top_cpu_pressure",
        "top_mem_pressure",
        "resource_pressure",
        "recovery_signal",
        "cpu_baseline_delta",
        "mem_baseline_delta",
        "disk_baseline_delta",
        "net_baseline_delta",
        "process_baseline_delta",
    ]
    + [f"{series}_{stat}" for series in SERIES_NAMES for stat in ROBUST_STAT_NAMES]
    + [
        "cpu_breach_count",
        "mem_breach_count",
        "cpu_threshold_headroom",
        "mem_threshold_headroom",
        "disk_floor_gap",
        "max_position_frac",
        "min_position_frac",
    ]
)

LEGACY_FEATURE_COUNT = 71
EWMA_ALPHA = 0.35

DEFAULT_BASELINE: Dict[str, float] = {
    "cpu": 35.0,
    "mem": 55.0,
    "disk": 50.0,
    "net": 0.0,
    "process": 120.0,
}


def normalize_baseline(baseline: Dict[str, object] | None) -> Dict[str, float]:
    merged = dict(DEFAULT_BASELINE)
    if baseline:
        for key in merged:
            try:
                merged[key] = float(baseline.get(key, merged[key]))  # type: ignore[union-attr]
            except Exception:
                pass
    return merged


def _slope(arr: np.ndarray) -> float:
    if len(arr) < 2 or np.allclose(arr, arr[0]):
        return 0.0
    x = np.arange(len(arr), dtype=float)
    return float(np.polyfit(x, arr, 1)[0])


def _legacy_stats(a: np.ndarray) -> List[float]:
    return [
        float(a[-1]),
        float(a.mean()),
        float(a.std(ddof=0)),
        float(a.min()),
        float(a.max()),
        float(a[-1] - a[0]),
        _slope(a),
        float(a.max() - a.min()),
    ]


def _pressure(value: float, threshold: int) -> float:
    return float(min(100.0, max(0.0, (value / max(1, threshold)) * 100.0)))


def _ewma(values: np.ndarray, alpha: float = EWMA_ALPHA) -> float:
    estimate = float(values[0])
    for value in values[1:]:
        estimate = alpha * float(value) + (1.0 - alpha) * estimate
    return estimate


def _robust_stats(a: np.ndarray) -> List[float]:
    center = float(np.median(a))
    mad = float(np.median(np.abs(a - center)))
    robust_z = abs(float(a[-1]) - center) / (1.4826 * mad + 1e-6)
    q10, q90 = (float(np.quantile(a, 0.10)), float(np.quantile(a, 0.90)))
    return [
        min(50.0, robust_z),
        _ewma(a),
        _ewma(a) - _ewma(a[: max(2, len(a) // 2)]),
        q10,
        q90,
        q90 - q10,
    ]


def _percentile(values: np.ndarray, q: float) -> float:
    return float(np.quantile(values, q))


def legacy_block(
    window: np.ndarray,
    disk_th: int,
    cpu_th: int = DEFAULT_CPU_TH,
    mem_th: int = DEFAULT_MEM_TH,
    baseline: Dict[str, object] | None = None,
) -> List[float]:
    """Faithful reimplementation of scripts/model_features.py build_features."""
    cpu = window[:, 0]
    mem = window[:, 1]
    disk = window[:, 2]
    net = window[:, 3] if window.shape[1] > 3 else np.zeros(len(window), dtype=float)
    proc = window[:, 4] if window.shape[1] > 4 else np.zeros(len(window), dtype=float)
    top_cpu = window[:, 5] if window.shape[1] > 5 else np.zeros(len(window), dtype=float)
    top_mem = window[:, 6] if window.shape[1] > 6 else np.zeros(len(window), dtype=float)
    baseline_values = normalize_baseline(baseline)

    disk_pressure = 0.0
    if disk[-1] < disk_th:
        disk_pressure = float(max(0.0, (disk_th - disk[-1]) / max(1, disk_th) * 100.0))

    cpu_pressure = _pressure(float(cpu[-1]), cpu_th)
    mem_pressure = _pressure(float(mem[-1]), mem_th)
    resource_pressure = (cpu_pressure * 0.42) + (mem_pressure * 0.42) + (disk_pressure * 0.16)
    recovery_signal = max(0.0, float(cpu[0] - cpu[-1])) * 0.4 + max(0.0, float(mem[0] - mem[-1])) * 0.4

    return (
        _legacy_stats(cpu)
        + _legacy_stats(mem)
        + _legacy_stats(disk)
        + _legacy_stats(net)
        + _legacy_stats(proc)
        + _legacy_stats(top_cpu)
        + _legacy_stats(top_mem)
        + [
            float(cpu[-1] - mem[-1]),
            float(mem[-1] - disk[-1]),
            float(cpu[-1] - disk[-1]),
            disk_pressure,
            mem_pressure,
            cpu_pressure,
            float(max(0.0, net[-1] - np.median(net))),
            float(proc[-1] - proc[0]),
            float(top_cpu[-1]),
            float(min(100.0, max(0.0, top_mem[-1] / 10.0))),
            float(resource_pressure),
            float(recovery_signal),
            float(cpu[-1] - baseline_values["cpu"]),
            float(mem[-1] - baseline_values["mem"]),
            float(disk[-1] - baseline_values["disk"]),
            float(net[-1] - baseline_values["net"]),
            float(proc[-1] - baseline_values["process"]),
        ]
    )


def robust_block(
    window: np.ndarray,
    cpu_th: int = DEFAULT_CPU_TH,
    mem_th: int = DEFAULT_MEM_TH,
    disk_th: int = DEFAULT_DISK_TH,
) -> List[float]:
    """Normalized, threshold-aware statistics computed from the same window."""
    features: List[float] = []
    for column in range(7):
        series = window[:, column] if window.shape[1] > column else np.zeros(len(window), dtype=float)
        features.extend(_robust_stats(np.asarray(series, dtype=float)))

    cpu = window[:, 0]
    mem = window[:, 1]
    disk = window[:, 2]
    floor = float(min(disk_th, 5.0))
    features.extend(
        [
            float(np.sum(cpu >= cpu_th)),
            float(np.sum(mem >= mem_th)),
            float(cpu_th - cpu[-1]),
            float(mem_th - mem[-1]),
            float(disk[-1] - floor),
            float(np.argmax(cpu).item()) / max(1, len(cpu) - 1),
            float(np.argmin(mem).item()) / max(1, len(mem) - 1),
        ]
    )
    return features


def build_features_v3(
    window: np.ndarray,
    disk_th: int,
    cpu_th: int = DEFAULT_CPU_TH,
    mem_th: int = DEFAULT_MEM_TH,
    baseline: Dict[str, object] | None = None,
) -> np.ndarray:
    """Compute the full v3 feature vector for one window.

    Returns a finite float vector of len(FEATURE_NAMES_V3); non-finite values
    are replaced with 0.0 so a single malformed sample cannot poison serving.
    """
    window = np.asarray(window, dtype=float)
    if window.ndim != 2 or window.shape[0] < WINDOW:
        raise ValueError(f"window must be 2-D with at least {WINDOW} samples, got shape {window.shape}")
    features = legacy_block(window, disk_th, cpu_th, mem_th, baseline) + robust_block(window, cpu_th, mem_th, disk_th)
    vector = np.asarray(features, dtype=float)
    vector[~np.isfinite(vector)] = 0.0
    return vector


def features_from_histories(
    histories: Dict[str, Sequence[float]],
    thresholds: Dict[str, int],
    baseline: Dict[str, object] | None = None,
) -> np.ndarray:
    """Build v3 features from the runtime JSON payload key names."""
    window = _window_from_histories(histories)
    return build_features_v3(
        window,
        thresholds.get("disk", DEFAULT_DISK_TH),
        thresholds.get("cpu", DEFAULT_CPU_TH),
        thresholds.get("mem", DEFAULT_MEM_TH),
        baseline,
    )


def _window_from_histories(histories: Dict[str, Sequence[float]]) -> np.ndarray:
    cpu = histories.get("cpu_history") or []
    mem = histories.get("mem_history") or []
    disk = histories.get("disk_history") or []
    length = min(len(cpu), len(mem), len(disk))
    if length < WINDOW:
        raise ValueError(f"histories must contain at least {WINDOW} samples, found {length}")

    def take(name: str) -> np.ndarray:
        values = histories.get(name) or []
        if not values:
            return np.zeros(length, dtype=float)
        return np.asarray(values[-length:], dtype=float)

    return np.column_stack(
        [
            np.asarray(cpu[-length:], dtype=float),
            np.asarray(mem[-length:], dtype=float),
            np.asarray(disk[-length:], dtype=float),
            take("net_history"),
            take("process_history"),
            take("top_process_cpu_history"),
            take("top_process_mem_history"),
        ]
    )


def window_from_runtime_payload(payload: Dict[str, object]) -> Tuple[np.ndarray, Dict[str, int]]:
    """Extract the model window and thresholds from a runtime features packet."""
    histories = {
        "cpu_history": payload.get("cpu_history", []),
        "mem_history": payload.get("mem_history", []),
        "disk_history": payload.get("disk_history", []),
        "net_history": payload.get("net_history", []),
        "process_history": payload.get("process_history", []),
        "top_process_cpu_history": payload.get("top_process_cpu_history", []),
        "top_process_mem_history": payload.get("top_process_mem_history", []),
    }
    thresholds = {
        "cpu": int(payload.get("cpu_threshold", DEFAULT_CPU_TH)),
        "mem": int(payload.get("mem_threshold", DEFAULT_MEM_TH)),
        "disk": int(payload.get("disk_threshold", DEFAULT_DISK_TH)),
    }
    return _window_from_histories(histories), thresholds

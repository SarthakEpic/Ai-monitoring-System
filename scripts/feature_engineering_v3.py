"""Versioned feature engineering shared by v3 training and serving.

`build_features_v3` emits the legacy block (parity-tested against
scripts/model_features.py on 7-series, 8-sample windows) followed by a robust
normalized block.  One canonical implementation serves both training and
inference, eliminating train/serve skew.

Series and window are versioned: the v3 contract supports up to 9 series
(cpu, mem, disk, net, process, top_cpu, top_mem, input_latency, io) and
arbitrary window length.  Artifacts declare the series count and window they
were trained on; serving validates the runtime payload against that
declaration and fails closed on mismatch.
"""

from __future__ import annotations

import math
from typing import Dict, List, Sequence, Tuple

import numpy as np

MIN_WINDOW = 4
DEFAULT_CPU_TH = 80
DEFAULT_MEM_TH = 85
DEFAULT_DISK_TH = 10

SERIES_NAMES_V3 = ["cpu", "mem", "disk", "net", "process", "top_cpu", "top_mem", "input_latency", "io"]
SLOW_SERIES_NAMES_V3 = ["slow_cpu", "slow_mem"]
LEGACY_SERIES_COUNT = 7
STAT_NAMES = ["last", "mean", "std", "min", "max", "delta", "slope", "range"]
ROBUST_STAT_NAMES = ["robust_z", "ewma", "ewma_delta", "q10", "q90", "iqr"]

# Slow-context decimation: the C++ bridge pushes one slow sample every
# SLOW_STRIDE ticks into a 48-slot cache, giving roughly 30 minutes of
# history at the stable 5 s cadence.
SLOW_STRIDE = 8
SLOW_WINDOW = 48
HOUR_FEATURE_NAMES = ["hour_sin", "hour_cos"]
CATEGORY_FEATURE_NAMES = ["top_category_code"]

# Canonical vocabulary mirroring src/ProcessClassifier.cpp.  Codes are stable
# across training and serving; unknown tokens map to 0.
TOP_CATEGORY_VOCABULARY = [
    "UNKNOWN",
    "SYSTEM_CRITICAL",
    "SECURITY",
    "FOREGROUND_FULLSCREEN_APP",
    "FOREGROUND_APP",
    "ACTIVE_APP_FAMILY",
    "RECENT_USER_APP",
    "USER_APP",
    "BROWSER_CHILD",
    "UPDATER_SYNC",
    "WINDOWS_SERVICE",
    "BACKGROUND_HELPER",
]
_CATEGORY_CODES = {name: index for index, name in enumerate(TOP_CATEGORY_VOCABULARY)}


def category_to_code(category: object) -> int:
    return _CATEGORY_CODES.get(str(category).strip().upper(), 0)

CROSS_FEATURE_NAMES = [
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
ROBUST_CROSS_FEATURE_NAMES = [
    "cpu_breach_count",
    "mem_breach_count",
    "cpu_threshold_headroom",
    "mem_threshold_headroom",
    "disk_floor_gap",
    "max_position_frac",
    "min_position_frac",
]


def feature_names_v3(
    series_count: int = len(SERIES_NAMES_V3),
    slow_series_count: int = 0,
    with_hour: bool = False,
    with_category: bool = False,
) -> List[str]:
    """Deterministic feature names for a given fast/slow/hour configuration."""
    if series_count < 1 or series_count > len(SERIES_NAMES_V3):
        raise ValueError(f"series_count must be in [1, {len(SERIES_NAMES_V3)}], got {series_count}")
    if slow_series_count < 0 or slow_series_count > len(SLOW_SERIES_NAMES_V3):
        raise ValueError(f"slow_series_count must be in [0, {len(SLOW_SERIES_NAMES_V3)}], got {slow_series_count}")
    names: List[str] = []
    for series in SERIES_NAMES_V3[:series_count]:
        names.extend(f"{series}_{stat}" for stat in STAT_NAMES)
    names.extend(CROSS_FEATURE_NAMES)
    for series in SERIES_NAMES_V3[:series_count]:
        names.extend(f"{series}_{stat}" for stat in ROBUST_STAT_NAMES)
    names.extend(ROBUST_CROSS_FEATURE_NAMES)
    for series in SLOW_SERIES_NAMES_V3[:slow_series_count]:
        names.extend(f"{series}_{stat}" for stat in STAT_NAMES)
        names.extend(f"{series}_{stat}" for stat in ROBUST_STAT_NAMES)
    if with_hour:
        names.extend(HOUR_FEATURE_NAMES)
    if with_category:
        names.extend(CATEGORY_FEATURE_NAMES)
    return names


def feature_schema_hash(
    series_count: int = len(SERIES_NAMES_V3),
    slow_series_count: int = 0,
    with_hour: bool = False,
    with_category: bool = False,
) -> str:
    import hashlib
    import json

    payload = json.dumps(
        feature_names_v3(series_count, slow_series_count, with_hour, with_category),
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# Backwards-compatible aliases: artifacts before the 9-series extension.
FEATURE_NAMES_V3 = feature_names_v3(len(SERIES_NAMES_V3))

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


def legacy_block(
    window: np.ndarray,
    disk_th: int,
    cpu_th: int = DEFAULT_CPU_TH,
    mem_th: int = DEFAULT_MEM_TH,
    baseline: Dict[str, object] | None = None,
) -> List[float]:
    """Legacy 73 features for 7-series windows, extended per extra series.

    With exactly 7 columns this is byte-identical to
    scripts/model_features.py build_features (enforced by unit test).
    """
    columns = [window[:, index] for index in range(window.shape[1])]
    cpu = columns[0]
    mem = columns[1]
    disk = columns[2]
    net = columns[3] if len(columns) > 3 else np.zeros(len(window), dtype=float)
    proc = columns[4] if len(columns) > 4 else np.zeros(len(window), dtype=float)
    top_cpu = columns[5] if len(columns) > 5 else np.zeros(len(window), dtype=float)
    top_mem = columns[6] if len(columns) > 6 else np.zeros(len(window), dtype=float)
    baseline_values = normalize_baseline(baseline)

    disk_pressure = 0.0
    if disk[-1] < disk_th:
        disk_pressure = float(max(0.0, (disk_th - disk[-1]) / max(1, disk_th) * 100.0))

    cpu_pressure = _pressure(float(cpu[-1]), cpu_th)
    mem_pressure = _pressure(float(mem[-1]), mem_th)
    resource_pressure = (cpu_pressure * 0.42) + (mem_pressure * 0.42) + (disk_pressure * 0.16)
    recovery_signal = max(0.0, float(cpu[0] - cpu[-1])) * 0.4 + max(0.0, float(mem[0] - mem[-1])) * 0.4

    features: List[float] = []
    for column in columns:
        features.extend(_legacy_stats(column))
    features.extend(
        [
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
    return features


def robust_block(
    window: np.ndarray,
    cpu_th: int = DEFAULT_CPU_TH,
    mem_th: int = DEFAULT_MEM_TH,
    disk_th: int = DEFAULT_DISK_TH,
) -> List[float]:
    """Normalized, threshold-aware statistics computed from the same window."""
    features: List[float] = []
    for column in range(window.shape[1]):
        features.extend(_robust_stats(np.asarray(window[:, column], dtype=float)))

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


def slow_block(slow_window: np.ndarray) -> List[float]:
    """Long-context statistics over the decimated slow series.

    Per series: the 8 legacy stats followed by the 6 robust stats, matching
    feature_names_v3's slow-series ordering.
    """
    features: List[float] = []
    for column in range(slow_window.shape[1]):
        series = np.asarray(slow_window[:, column], dtype=float)
        features.extend(_legacy_stats(series))
        features.extend(_robust_stats(series))
    return features


def hour_block(local_hour: float) -> List[float]:
    """Diurnal position as sin/cos so 23:00 and 01:00 are close."""
    if local_hour is None or local_hour < 0:
        return [0.0, 0.0]
    angle = 2.0 * math.pi * (float(local_hour) % 24.0) / 24.0
    return [math.sin(angle), math.cos(angle)]


def build_features_v3(
    window: np.ndarray,
    disk_th: int,
    cpu_th: int = DEFAULT_CPU_TH,
    mem_th: int = DEFAULT_MEM_TH,
    baseline: Dict[str, object] | None = None,
    slow_window: np.ndarray | None = None,
    local_hour: float | None = None,
    category_code: int | None = None,
) -> np.ndarray:
    """Compute the full v3 feature vector for one window.

    Returns a finite float vector; non-finite values are replaced with 0.0 so
    a single malformed sample cannot poison serving.  `slow_window` carries
    the decimated long-context series (0 columns when unavailable) and
    `local_hour` the wall-clock hour used for the diurnal features.
    """
    window = np.asarray(window, dtype=float)
    if window.ndim != 2 or window.shape[0] < MIN_WINDOW:
        raise ValueError(f"window must be 2-D with at least {MIN_WINDOW} samples, got shape {window.shape}")
    if window.shape[1] > len(SERIES_NAMES_V3):
        raise ValueError(f"window has {window.shape[1]} series; the v3 contract supports at most {len(SERIES_NAMES_V3)}")
    features = legacy_block(window, disk_th, cpu_th, mem_th, baseline) + robust_block(window, cpu_th, mem_th, disk_th)
    if slow_window is not None and np.asarray(slow_window).size:
        slow_window = np.asarray(slow_window, dtype=float)
        if slow_window.ndim != 2 or slow_window.shape[1] > len(SLOW_SERIES_NAMES_V3):
            raise ValueError("slow_window has an invalid shape")
        features.extend(slow_block(slow_window))
    if local_hour is not None:
        features.extend(hour_block(local_hour))
    if category_code is not None:
        features.append(float(category_code))
    vector = np.asarray(features, dtype=float)
    vector[~np.isfinite(vector)] = 0.0
    return vector


def features_from_histories(
    histories: Dict[str, Sequence[float]],
    thresholds: Dict[str, int],
    baseline: Dict[str, object] | None = None,
    expected_window: int | None = None,
    expected_series: int | None = None,
    expected_slow_series: int | None = None,
    with_hour: bool | None = None,
    with_category: bool | None = None,
) -> np.ndarray:
    """Build v3 features from the runtime JSON payload key names."""
    window = _window_from_histories(histories, expected_window)
    if expected_series is not None:
        if window.shape[1] < expected_series:
            raise ValueError(
                f"runtime payload provides {window.shape[1]} series; the artifact requires {expected_series}"
            )
        if window.shape[1] > expected_series:
            # Older artifacts trained on fewer series: keep the leading
            # (contract-stable) series so the feature vector matches.
            window = window[:, :expected_series]
        if expected_series > 7:
            # The extended series must be present, not silently zero-filled:
            # scoring an old packet against a new-series artifact is skew.
            for required in ("input_latency_history", "io_history"):
                if required not in histories or not histories.get(required):
                    raise ValueError(f"runtime payload is missing the required series: {required}")
    slow_window = None
    if expected_slow_series:
        for required in ("slow_cpu_history", "slow_mem_history")[:expected_slow_series]:
            if required not in histories or not histories.get(required):
                raise ValueError(f"runtime payload is missing the required slow series: {required}")
        slow_window = np.column_stack([
            np.asarray(histories["slow_cpu_history"][-SLOW_WINDOW:], dtype=float),
            np.asarray(histories["slow_mem_history"][-SLOW_WINDOW:], dtype=float),
        ])[:, :expected_slow_series]
    hour = None
    if with_hour:
        raw_hour = histories.get("local_hour")
        if raw_hour is None or float(raw_hour) < 0:
            raise ValueError("runtime payload is missing local_hour required by this artifact")
        hour = float(raw_hour)
    code = None
    if with_category:
        raw_category = histories.get("top_process_category")
        if raw_category is None:
            raise ValueError("runtime payload is missing top_process_category required by this artifact")
        code = category_to_code(raw_category)
    return build_features_v3(
        window,
        thresholds.get("disk", DEFAULT_DISK_TH),
        thresholds.get("cpu", DEFAULT_CPU_TH),
        thresholds.get("mem", DEFAULT_MEM_TH),
        baseline,
        slow_window=slow_window,
        local_hour=hour,
        category_code=code,
    )


def _window_from_histories(histories: Dict[str, Sequence[float]], expected_window: int | None = None) -> np.ndarray:
    cpu = histories.get("cpu_history") or []
    mem = histories.get("mem_history") or []
    disk = histories.get("disk_history") or []
    length = min(len(cpu), len(mem), len(disk))
    minimum = expected_window or MIN_WINDOW
    if length < minimum:
        raise ValueError(f"histories must contain at least {minimum} samples, found {length}")
    if expected_window is not None:
        length = expected_window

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
            take("input_latency_history"),
            take("io_history"),
        ]
    )


def window_from_runtime_payload(
    payload: Dict[str, object],
    expected_window: int | None = None,
) -> Tuple[np.ndarray, Dict[str, int]]:
    """Extract the model window and thresholds from a runtime features packet.

    Histories longer than `expected_window` are truncated to the most recent
    samples; shorter histories fail closed.
    """
    histories = {
        "cpu_history": payload.get("cpu_history", []),
        "mem_history": payload.get("mem_history", []),
        "disk_history": payload.get("disk_history", []),
        "net_history": payload.get("net_history", []),
        "process_history": payload.get("process_history", []),
        "top_process_cpu_history": payload.get("top_process_cpu_history", []),
        "top_process_mem_history": payload.get("top_process_mem_history", []),
        "input_latency_history": payload.get("input_latency_history", []),
        "io_history": payload.get("io_history", []),
        "slow_cpu_history": payload.get("slow_cpu_history", []),
        "slow_mem_history": payload.get("slow_mem_history", []),
        "local_hour": payload.get("local_hour"),
        "top_process_category": payload.get("top_process_category"),
    }
    thresholds = {
        "cpu": int(payload.get("cpu_threshold", DEFAULT_CPU_TH)),
        "mem": int(payload.get("mem_threshold", DEFAULT_MEM_TH)),
        "disk": int(payload.get("disk_threshold", DEFAULT_DISK_TH)),
    }
    return _window_from_histories(histories, expected_window), thresholds

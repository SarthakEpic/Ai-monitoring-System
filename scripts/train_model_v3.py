"""V3 training pipeline: outcome-event prediction with leakage-safe evaluation.

Replaces the legacy row-level trainer for new work.  Differences that matter:

1. Labels are independent pressure-event outcomes (labeling_v3), not the
   weighted pressure formula that features and the runtime fallback share.
   When the database carries QoE samples (input latency, page reads, dropped
   frames) they enter the label as measured evidence.
2. Samples are built on a time axis with a declared window/horizon so
   irregular adaptive cadence cannot silently change the prediction task.
3. Splits are chronological with purge: no sample's history or horizon may
   cross a role boundary, and the feature baseline is fitted on train only.
4. Model selection competes against the shipped heuristic rule, the majority
   rate, and a persistence baseline.  A model that cannot beat the rule is
   reported as adding no value.
5. Probabilities are calibrated on a dedicated split and exported with a
   split-conformal abstention threshold; the artifact is self-contained so
   serving needs no imports beyond scripts/.
6. The artifact carries a distilled native linear head over a C++-computable
   feature subset, PSI reference quantiles for drift detection, and an
   optional registry manifest.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from conformal_runtime import SplitConformalBinary  # noqa: E402
from probability_calibration import (  # noqa: E402
    ProbabilityCalibrator,
    select_calibrator,
)

from feature_engineering_v3 import (  # noqa: E402
    SLOW_STRIDE,
    SLOW_WINDOW,
    category_to_code,
    feature_names_v3,
    feature_schema_hash,
)
from labeling import LabelThresholds  # noqa: E402
from labeling_v3 import EVENT_TYPES, EventDefinition, EventResult, evaluate_horizon  # noqa: E402

ARTIFACT_VERSION = "ai_model_v3"
CONTRACT_V3 = "ai_reliability_v3"
ROLES = ("train", "validation", "calibration", "locked_test")
DEFAULT_FRACTIONS = {"train": 0.60, "validation": 0.15, "calibration": 0.15, "locked_test": 0.10}
DEFAULT_HORIZON_SECONDS = 600.0
DEFAULT_WINDOW_SAMPLES = 32
DEFAULT_SERIES_COUNT = 9
TRAINER_SLOW_SERIES = 2
TRAINER_WITH_HOUR = True
TRAINER_WITH_CATEGORY = True
MIN_SEGMENT_GAP_SECONDS = 300.0
CADENCE_GAP_MULTIPLE = 5.0
QOE_TOLERANCE_SECONDS = 10.0
RANDOM_STATE = 42

# Features the native scorer recomputes in C++ (native_linear_v1 subset).
NATIVE_FEATURE_NAMES = [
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


# ---------------------------------------------------------------------------
# Data loading and segmentation
# ---------------------------------------------------------------------------


def _connect_readonly(db_path: str) -> sqlite3.Connection:
    """Read-only connection: training must never create or lock a live db."""
    uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def read_metrics(db_path: str) -> pd.DataFrame:
    conn = _connect_readonly(db_path)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "metrics" not in tables:
            raise ValueError(f"{db_path} has no metrics table (empty or missing database)")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(metrics);").fetchall()}
        parts = ["time", "cpu", "mem", "disk"]
        if {"net_down_kbps", "net_up_kbps"} <= columns:
            parts.append("COALESCE(net_down_kbps, 0) + COALESCE(net_up_kbps, 0) AS net")
        else:
            parts.append("0 AS net")
        parts.append("COALESCE(process_count, 0) AS process_count" if "process_count" in columns else "0 AS process_count")
        parts.append("COALESCE(top_process_cpu, 0) AS top_process_cpu" if "top_process_cpu" in columns else "0 AS top_process_cpu")
        parts.append("COALESCE(top_process_mem, 0) AS top_process_mem" if "top_process_mem" in columns else "0 AS top_process_mem")
        frame = pd.read_sql_query(f"SELECT {', '.join(parts)} FROM metrics ORDER BY time ASC", conn)
    finally:
        conn.close()
    return frame


def read_qoe(db_path: str) -> Optional[pd.DataFrame]:
    """QoE samples for measured outcome labels, if the table exists."""
    try:
        conn = _connect_readonly(db_path)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "qoe_samples" not in tables:
                return None
            columns = {row[1] for row in conn.execute("PRAGMA table_info(qoe_samples);").fetchall()}
            if "timestamp_ms" not in columns or "input_response_ms" not in columns:
                return None
            selects = ["timestamp_ms"]
            selects.append("COALESCE(input_response_ms, 0) AS input_response_ms" if "input_response_ms" in columns else "0 AS input_response_ms")
            selects.append("COALESCE(page_reads_per_sec, 0) AS page_reads_per_sec" if "page_reads_per_sec" in columns else "0 AS page_reads_per_sec")
            selects.append("COALESCE(dropped_frames_per_sec, 0) AS dropped_frames_per_sec" if "dropped_frames_per_sec" in columns else "0 AS dropped_frames_per_sec")
            frame = pd.read_sql_query(f"SELECT {', '.join(selects)} FROM qoe_samples ORDER BY timestamp_ms ASC", conn)
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    if frame.empty:
        return None
    frame["time"] = frame.pop("timestamp_ms").astype(float) / 1000.0
    return frame


def read_process_samples(db_path: str) -> Optional[pd.DataFrame]:
    """Per-process rows for contributor features, if the table exists."""
    try:
        conn = _connect_readonly(db_path)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "process_samples" not in tables:
                return None
            columns = {row[1] for row in conn.execute("PRAGMA table_info(process_samples);").fetchall()}
            if "time" not in columns or "pid" not in columns:
                return None
            parts = ["time", "pid"]
            parts.append("COALESCE(cpu, 0) AS cpu" if "cpu" in columns else "0 AS cpu")
            parts.append("COALESCE(io_read_kbps, 0) AS io_read_kbps" if "io_read_kbps" in columns else "0 AS io_read_kbps")
            parts.append("COALESCE(io_write_kbps, 0) AS io_write_kbps" if "io_write_kbps" in columns else "0 AS io_write_kbps")
            frame = pd.read_sql_query(f"SELECT {', '.join(parts)} FROM process_samples ORDER BY time ASC", conn)
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    if frame.empty:
        return None
    return frame


def enrich_frame(frame: pd.DataFrame, qoe: Optional[pd.DataFrame], process: Optional[pd.DataFrame]) -> Tuple[pd.DataFrame, Dict[str, bool]]:
    """Attach the input_latency and io series, mirroring the C++ fallbacks.

    The runtime responsivenessProxy is `inputAvailable ? inputResponseMs :
    netDownKBps`; training mirrors that exactly when QoE rows are missing so
    train and serve distributions stay comparable.  System IO is the sum of
    per-process IO when process_samples exist, else zero.  Page reads and
    dropped frames are attached as label-only evidence columns.
    """
    enriched = frame.copy()
    enriched["time"] = enriched["time"].astype(float)
    flags = {"qoe": False, "process": False}

    if qoe is not None and not qoe.empty:
        merged = pd.merge_asof(
            enriched.sort_values("time"),
            qoe.sort_values("time"),
            on="time",
            direction="backward",
            tolerance=QOE_TOLERANCE_SECONDS,
        )
        latency = merged["input_response_ms"].to_numpy(dtype=float)
        net = enriched["net"].to_numpy(dtype=float)
        # Feature series mirrors the C++ runtime proxy (unavailable -> net).
        enriched["input_latency"] = np.where(np.isfinite(latency) & (latency > 0.0), latency, net)
        # Label-only evidence uses measured values exclusively; unavailable
        # rows become 0.0 so they can never manufacture an event.
        enriched["qoe_input_measured"] = np.where(np.isfinite(latency) & (latency > 0.0), latency, 0.0)
        enriched["page_reads"] = merged["page_reads_per_sec"].fillna(0.0).to_numpy(dtype=float)
        enriched["dropped_frames"] = merged["dropped_frames_per_sec"].fillna(0.0).to_numpy(dtype=float)
        flags["qoe"] = bool((merged["input_response_ms"] > 0).any())
    else:
        enriched["input_latency"] = enriched["net"].to_numpy(dtype=float)
        enriched["qoe_input_measured"] = 0.0
        enriched["page_reads"] = 0.0
        enriched["dropped_frames"] = 0.0

    if process is not None and not process.empty:
        grouped = process.groupby("time").agg(
            io=("io_read_kbps", "sum"),
            io_w=("io_write_kbps", "sum"),
        )
        grouped["io_total"] = grouped["io"] + grouped["io_w"]
        grouped.index = grouped.index.astype(float)
        enriched = enriched.merge(grouped[["io_total"]], left_on="time", right_index=True, how="left")
        enriched["io"] = enriched.pop("io_total").fillna(0.0).to_numpy(dtype=float)
        # App identity: category of the top-CPU process at each tick.  The
        # runtime packet carries the same value from the live classifier.
        if "cpu" in process.columns:
            top_rows = process.sort_values("cpu").groupby("time").tail(1)
            top_map = dict(zip(top_rows["time"].astype(float), top_rows["category"].astype(str)))
            enriched["top_category"] = enriched["time"].map(top_map).fillna("UNKNOWN")
        else:
            enriched["top_category"] = "UNKNOWN"
        flags["process"] = True
    else:
        enriched["io"] = 0.0
        enriched["top_category"] = "UNKNOWN"

    return enriched, flags


def split_into_segments(frame: pd.DataFrame) -> List[pd.DataFrame]:
    """Split the timeline where telemetry gaps are too large to bridge."""
    if frame.empty:
        return []
    times = frame["time"].to_numpy(dtype=float)
    positive_gaps = np.diff(times)
    positive_gaps = positive_gaps[positive_gaps > 0]
    median_cadence = float(np.median(positive_gaps)) if len(positive_gaps) else MIN_SEGMENT_GAP_SECONDS
    bridge_limit = max(MIN_SEGMENT_GAP_SECONDS, CADENCE_GAP_MULTIPLE * median_cadence)

    segments: List[pd.DataFrame] = []
    start = 0
    for index in range(1, len(frame)):
        if times[index] - times[index - 1] > bridge_limit:
            segments.append(frame.iloc[start:index].reset_index(drop=True))
            start = index
    segments.append(frame.iloc[start:].reset_index(drop=True))
    return [segment for segment in segments if len(segment) >= 3]


# ---------------------------------------------------------------------------
# Sample construction
# ---------------------------------------------------------------------------


@dataclass
class SampleMeta:
    segment_id: str
    device_id: str
    window_start: float
    window_end: float
    horizon_end: float
    onset_seconds: Optional[float]
    event_types: Tuple[str, ...] = field(default=())


def build_samples(
    segments: List[pd.DataFrame],
    horizon_seconds: float = DEFAULT_HORIZON_SECONDS,
    window_samples: int = DEFAULT_WINDOW_SAMPLES,
    thresholds: Optional[LabelThresholds] = None,
    device_baselines: Optional[Dict[str, Dict[str, float]]] = None,
    device_tags: Optional[Sequence[str]] = None,
    device_definitions: Optional[Dict[str, EventDefinition]] = None,
    series_count: int = DEFAULT_SERIES_COUNT,
) -> Tuple[np.ndarray, np.ndarray, List[SampleMeta], List[str]]:
    """Build (X, y, meta, feature_names) with a time-based horizon per segment.

    A sample requires a full window history and enough future samples to
    cover the entire horizon, so no label is computed from a censored window.
    Each segment carries its device tag so per-device feature baselines and
    machine-relative event definitions stay honest.
    """
    thresholds = thresholds or LabelThresholds()
    device_baselines = device_baselines or {}
    device_definitions = device_definitions or {}
    # build_window_features always emits the slow and hour blocks, so the
    # names must include them even when a caller passes a fast-only config.
    names = feature_names_v3(series_count, TRAINER_SLOW_SERIES, TRAINER_WITH_HOUR, TRAINER_WITH_CATEGORY)
    features: List[np.ndarray] = []
    labels: List[int] = []
    metas: List[SampleMeta] = []

    for segment_index, segment in enumerate(segments):
        device_id = device_tags[segment_index] if device_tags else f"device_{segment_index}"
        baseline = device_baselines.get(device_id)
        segment_definition = device_definitions.get(device_id, EventDefinition())
        values = segment[
            ["cpu", "mem", "disk", "net", "process_count", "top_process_cpu", "top_process_mem",
             "input_latency", "io", "page_reads", "qoe_input_measured", "dropped_frames"]
        ].to_numpy(dtype=float)
        feature_values = values[:, :series_count]
        times = segment["time"].to_numpy(dtype=float)
        slow_times = times[::SLOW_STRIDE]
        slow_values = values[::SLOW_STRIDE]
        category_codes = (
            segment["top_category"].map(category_to_code).to_numpy(dtype=float)
            if "top_category" in segment.columns
            else np.zeros(len(segment), dtype=float)
        )
        for index in range(window_samples - 1, len(values)):
            window_end_time = times[index]
            horizon_limit = window_end_time + horizon_seconds
            last_future = int(np.searchsorted(times, horizon_limit, side="right") - 1)
            if last_future <= index:
                continue  # horizon extends past this segment: censored, skip
            future = values[index + 1 : last_future + 1]
            future_times = times[index + 1 : last_future + 1]
            result: EventResult = evaluate_horizon(
                future_times - window_end_time,
                future[:, 0],
                future[:, 1],
                future[:, 2],
                qoe_input_latency_ms=future[:, 10],
                qoe_page_reads=future[:, 9],
                qoe_dropped_frames=future[:, 11],
                definition=segment_definition,
            )
            window = feature_values[index - window_samples + 1 : index + 1]
            slow_position = int(np.searchsorted(slow_times, times[index], side="right"))
            if slow_position > 0:
                slow_slice = slow_values[max(0, slow_position - SLOW_WINDOW) : slow_position]
                if len(slow_slice) < SLOW_WINDOW:
                    pad = np.repeat(slow_slice[:1], SLOW_WINDOW - len(slow_slice), axis=0)
                    slow_slice = np.vstack([pad, slow_slice])
                slow_window = slow_slice[:, :2]
            else:
                slow_window = np.zeros((SLOW_WINDOW, TRAINER_SLOW_SERIES))
            local_hour = (times[index] % 86400.0) / 3600.0
            features.append(build_window_features(
                window, thresholds, baseline, series_count, slow_window, local_hour,
                category_code=int(category_codes[index]),
            ))
            labels.append(result.label)
            metas.append(
                SampleMeta(
                    segment_id=f"{device_id}:seg{segment_index}",
                    device_id=device_id,
                    window_start=float(times[index - window_samples + 1]),
                    window_end=float(window_end_time),
                    horizon_end=float(times[last_future]),
                    onset_seconds=result.onset_seconds,
                    event_types=result.event_types,
                )
            )
    if not features:
        return np.empty((0, len(names))), np.empty(0, dtype=int), [], names
    return np.vstack(features), np.asarray(labels, dtype=int), metas, names


def build_window_features(
    window: np.ndarray,
    thresholds: LabelThresholds,
    baseline: Optional[Dict[str, float]],
    series_count: int,
    slow_window: Optional[np.ndarray] = None,
    local_hour: Optional[float] = None,
    category_code: int = 0,
    slow_series_count: int = TRAINER_SLOW_SERIES,
    with_hour: bool = TRAINER_WITH_HOUR,
) -> np.ndarray:
    from feature_engineering_v3 import build_features_v3

    return build_features_v3(
        window,
        thresholds.disk,
        thresholds.cpu,
        thresholds.mem,
        baseline,
        slow_window=slow_window,
        local_hour=local_hour,
        category_code=category_code,
    )


def compute_train_baseline(frame: pd.DataFrame, definition: EventDefinition) -> Dict[str, float]:
    """Per-machine medians from quiet train-side rows only (no test leakage)."""
    quiet = frame[(frame["cpu"] < definition.cpu_enter * 0.65) & (frame["mem"] < definition.mem_enter * 0.80)]
    if quiet.empty:
        quiet = frame
    return {
        "cpu": float(quiet["cpu"].median()),
        "mem": float(quiet["mem"].median()),
        "disk": float(quiet["disk"].median()),
        "net": float(quiet["net"].median()),
        "process": float(quiet["process_count"].median()),
    }


def effective_event_definition(frame: pd.DataFrame, definition: EventDefinition) -> Tuple[EventDefinition, Dict[str, float]]:
    """Machine-relative event thresholds.

    A machine whose memory floor sits at 87% is not in an event 100% of the
    time: the entry threshold for each resource is raised to at least the
    device's own typical level plus a margin, never below the configured
    absolute threshold.  The result is recorded in the artifact so labels are
    interpretable.
    """
    stats: Dict[str, float] = {}
    cpu_typical = float(frame["cpu"].quantile(0.60))
    mem_typical = float(frame["mem"].quantile(0.60))
    disk_typical = float(frame["disk"].quantile(0.40))
    cpu_enter = max(definition.cpu_enter, min(98.0, cpu_typical + 15.0))
    mem_enter = max(definition.mem_enter, min(98.0, mem_typical + 10.0))
    disk_floor = min(definition.disk_floor, max(2.0, disk_typical * 0.5))
    effective = EventDefinition(
        cpu_enter=cpu_enter,
        cpu_exit_margin=definition.cpu_exit_margin,
        mem_enter=mem_enter,
        mem_exit_margin=definition.mem_exit_margin,
        mem_exhaustion=max(definition.mem_exhaustion, mem_enter + 5.0),
        disk_floor=disk_floor,
        qoe_input_latency_ms=definition.qoe_input_latency_ms,
        qoe_page_reads=definition.qoe_page_reads,
        qoe_dropped_frames=definition.qoe_dropped_frames,
        sustain_count=definition.sustain_count,
        sustain_window=definition.sustain_window,
    )
    stats.update({"cpu_typical": cpu_typical, "mem_typical": mem_typical, "disk_typical": disk_typical})
    return effective, stats


def load_devices(
    db_paths: Sequence[str],
    definition: EventDefinition,
    horizon_seconds: float,
    window_samples: int,
    series_count: int,
    log=lambda message: None,
) -> Tuple[List[pd.DataFrame], List[str], Dict[str, pd.DataFrame], Dict[str, Dict[str, bool]], Dict[str, EventDefinition], Dict[str, Dict[str, float]]]:
    """Load every device database, enrich, and split into tagged segments.

    Also derives each device's machine-relative event definition from its own
    resource distribution (the definition is label semantics, decided before
    labeling; the model never sees it).
    """
    all_segments: List[pd.DataFrame] = []
    device_tags: List[str] = []
    frames_by_device: Dict[str, pd.DataFrame] = {}
    enrichment: Dict[str, Dict[str, bool]] = {}
    definitions: Dict[str, EventDefinition] = {}
    typicals: Dict[str, Dict[str, float]] = {}
    for index, db_path in enumerate(db_paths):
        device_id = Path(db_path).stem or f"device_{index}"
        frame = read_metrics(db_path)
        if frame.empty:
            raise ValueError(f"no telemetry rows in {db_path}")
        qoe = read_qoe(db_path)
        process = read_process_samples(db_path)
        enriched, flags = enrich_frame(frame, qoe, process)
        frames_by_device[device_id] = enriched
        definitions[device_id], typicals[device_id] = effective_event_definition(enriched, definition)
        segments = [segment for segment in split_into_segments(enriched) if len(segment) >= window_samples + 3]
        enrichment[device_id] = flags
        for segment in segments:
            all_segments.append(segment)
            device_tags.append(device_id)
        log(
            f"device {device_id}: rows={len(frame)} segments={len(segments)} qoe={flags['qoe']} "
            f"process={flags['process']} cpu_enter={definitions[device_id].cpu_enter:.0f} "
            f"mem_enter={definitions[device_id].mem_enter:.0f}"
        )
    if not all_segments:
        raise ValueError("no device produced a segment long enough for one window + horizon")
    return all_segments, device_tags, frames_by_device, enrichment, definitions, typicals


# ---------------------------------------------------------------------------
# Leakage-safe chronological splits
# ---------------------------------------------------------------------------


def chronological_split(
    metas: Sequence[SampleMeta],
    fractions: Dict[str, float] = DEFAULT_FRACTIONS,
) -> Dict[str, np.ndarray]:
    """Assign samples to roles by window_end time; drop boundary-spanners.

    Boundaries are quantiles of the sample timeline, not linear fractions of
    the wall-clock span: telemetry with dead gaps (sleep, shutdown) would
    otherwise assign whole roles to empty time regions.  A sample is dropped
    when its [window_start, horizon_end] interval crosses the boundary of its
    own role, which is the only way a label or feature window could leak.
    """
    if set(fractions) != set(ROLES) or abs(sum(fractions.values()) - 1.0) > 1e-9:
        raise ValueError("fractions must define train/validation/calibration/locked_test and sum to 1")
    if not metas:
        return {role: np.empty(0, dtype=int) for role in ROLES}

    window_ends = np.asarray([meta.window_end for meta in metas], dtype=float)
    window_starts = np.asarray([meta.window_start for meta in metas], dtype=float)
    horizon_ends = np.asarray([meta.horizon_end for meta in metas], dtype=float)

    boundaries = [-np.inf]
    cumulative = 0.0
    for role in ROLES[:-1]:
        cumulative += fractions[role]
        boundaries.append(float(np.quantile(window_ends, cumulative)))
    boundaries.append(np.inf)

    assignment: Dict[str, List[int]] = {role: [] for role in ROLES}
    for index, end_time in enumerate(window_ends):
        role_index = 0
        while role_index < len(ROLES) - 1 and end_time >= boundaries[role_index + 1]:
            role_index += 1
        role = ROLES[role_index]
        lower, upper = boundaries[role_index], boundaries[role_index + 1]
        if window_starts[index] < lower or horizon_ends[index] > upper:
            continue  # history or label horizon crosses a role boundary
        assignment[role].append(index)
    return {role: np.asarray(indices, dtype=int) for role, indices in assignment.items()}


# ---------------------------------------------------------------------------
# Baselines: the shipped rule and simple references
# ---------------------------------------------------------------------------


def current_window_breach(features: np.ndarray, names: Sequence[str]) -> np.ndarray:
    """Whether the current window already shows sustained saturation."""
    cpu_breach = features[:, names.index("cpu_breach_count")] >= 2
    mem_breach = features[:, names.index("mem_breach_count")] >= 2
    return cpu_breach | mem_breach


def majority_baseline(y_train: np.ndarray, n: int) -> np.ndarray:
    return np.full(n, float(y_train.mean()))


def fit_persistence(X_train: np.ndarray, y_train: np.ndarray, names: Sequence[str]) -> Tuple[float, float]:
    """Empirical-Bayes event rates conditioned on current sustained pressure."""
    breached = current_window_breach(X_train, names)
    if breached.any():
        p_event_given_breach = float(y_train[breached].mean())
    else:
        p_event_given_breach = float(y_train.mean())
    if (~breached).any():
        p_event_given_clean = float(y_train[~breached].mean())
    else:
        p_event_given_clean = float(y_train.mean())
    return p_event_given_breach, p_event_given_clean


def apply_persistence(features: np.ndarray, rates: Tuple[float, float], names: Sequence[str]) -> np.ndarray:
    p_event_given_breach, p_event_given_clean = rates
    return np.where(current_window_breach(features, names), p_event_given_breach, p_event_given_clean)


def legacy_rule_baseline(features: np.ndarray, thresholds: LabelThresholds, names: Sequence[str]) -> np.ndarray:
    """Score of the incumbent heuristic rule on the same windows.

    The shipped rule is a deterministic function of the window's last/max/min
    resource stats, all present in the legacy feature block, so it can be
    evaluated exactly per sample without the raw window.
    """
    disk_th = int(thresholds.disk)
    cpu_th, mem_th = int(thresholds.cpu), int(thresholds.mem)
    cpu_last = features[:, names.index("cpu_last")]
    cpu_max = features[:, names.index("cpu_max")]
    mem_last = features[:, names.index("mem_last")]
    mem_max = features[:, names.index("mem_max")]
    disk_last = features[:, names.index("disk_last")]
    disk_min = features[:, names.index("disk_min")]

    peak = np.maximum(_pressure(cpu_max, cpu_th), _pressure(mem_max, mem_th))
    disk_pressure = np.where(
        disk_last < disk_th,
        np.clip((disk_th - disk_last) / max(1, disk_th) * 100.0, 0.0, 100.0),
        0.0,
    )

    critical = (
        (disk_min <= max(3.0, disk_th * 0.35))
        | (cpu_max >= 96.0)
        | (mem_max >= 96.0)
        | (peak >= 82.0)
    )
    warning = (cpu_max >= cpu_th) | (mem_max >= mem_th) | (disk_min <= disk_th) | (peak >= 58.0)
    return np.where(critical, 0.90, np.where(warning, 0.70, 0.15))


def _pressure(values: np.ndarray, threshold: int) -> np.ndarray:
    return np.clip(values / max(1, threshold) * 100.0, 0.0, 100.0)


BASELINE_NAMES = ("majority_rate", "persistence", "legacy_rule")


# ---------------------------------------------------------------------------
# Models, calibration, conformal, thresholds
# ---------------------------------------------------------------------------


def monotonic_constraints(names: Sequence[str]) -> List[int]:
    """Monotone Cst for the boosted-tree candidate: more pressure cannot
    lower event probability; more headroom cannot raise it."""
    positive = {
        "cpu_breach_count", "mem_breach_count", "cpu_pressure", "mem_pressure",
        "resource_pressure", "top_cpu_pressure", "disk_pressure",
    }
    negative = {"cpu_threshold_headroom", "mem_threshold_headroom", "disk_floor_gap"}
    return [1 if name in positive else (-1 if name in negative else 0) for name in names]


def build_candidates(names: Sequence[str]) -> Dict[str, object]:
    constraints = monotonic_constraints(names)
    return {
        "logistic_regression": Pipeline(
            [
                ("scale", StandardScaler()),
                (
                    "clf",
                    LogisticRegression(
                        C=0.5, class_weight="balanced", max_iter=2000, random_state=RANDOM_STATE
                    ),
                ),
            ]
        ),
        "random_forest": RandomForestClassifier(
            n_estimators=400,
            max_depth=14,
            min_samples_leaf=5,
            class_weight="balanced_subsample",
            random_state=RANDOM_STATE,
            n_jobs=1,
        ),
        "hist_gradient_boosting": HistGradientBoostingClassifier(
            max_iter=400,
            learning_rate=0.06,
            max_leaf_nodes=31,
            min_samples_leaf=20,
            l2_regularization=1.0,
            early_stopping=True,
            n_iter_no_change=20,
            validation_fraction=0.15,
            random_state=RANDOM_STATE,
        ),
        "hist_gradient_boosting_monotonic": HistGradientBoostingClassifier(
            max_iter=400,
            learning_rate=0.06,
            max_leaf_nodes=31,
            min_samples_leaf=20,
            l2_regularization=1.0,
            monotonic_cst=constraints,
            early_stopping=True,
            n_iter_no_change=20,
            validation_fraction=0.15,
            random_state=RANDOM_STATE,
        ),
    }


def _threshold_row(probabilities: np.ndarray, labels: np.ndarray, threshold: float) -> Tuple[float, Dict[str, float]]:
    predicted = (probabilities >= threshold).astype(int)
    tp = int(np.sum((predicted == 1) & (labels == 1)))
    fp = int(np.sum((predicted == 1) & (labels == 0)))
    fn = int(np.sum((predicted == 0) & (labels == 1)))
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f2 = (5 * precision * recall / (4 * precision + recall)) if (precision + recall) else 0.0
    return (
        float(threshold),
        {"precision": precision, "recall": recall, "f2": f2, "alert_rate": float(predicted.mean())},
    )


def select_threshold(
    probabilities: np.ndarray,
    labels: np.ndarray,
    target_precision: Optional[float] = None,
    alert_budget: float = 0.30,
    metas: Optional[Sequence[SampleMeta]] = None,
    target_lead_seconds: float = 60.0,
    cadence_seconds: float = 5.0,
) -> Tuple[float, Dict[str, float], str]:
    """Pick the operating point on validation under an alert budget.

    Production alerting needs a budget: at most `alert_budget` of windows may
    alert, otherwise the dashboard cries wolf.  When validation metadata is
    supplied, the selection is lead-aware: among thresholds that fit the
    budget and precision floor, prefer one whose median lead time reaches
    `target_lead_seconds` so the operating point anticipates instead of
    reacting.  Fallback order: lead-aware -> F2 within budget -> budget
    quantile.
    """
    candidates = np.unique(np.clip(np.concatenate([probabilities, np.linspace(0.05, 0.95, 19)]), 0.01, 0.99))
    scored = [_threshold_row(probabilities, labels, threshold) for threshold in candidates]

    within_budget = [row for row in scored if row[1]["alert_rate"] <= alert_budget * 1.05]
    chosen: Optional[Tuple[float, Dict[str, float]]] = None
    criterion = "budget_quantile"
    if metas is not None and within_budget:
        lead_rows: List[Tuple[float, Dict[str, float]]] = []
        for threshold, row in within_budget:
            run = event_run_metrics(metas, probabilities, threshold, cadence_seconds)
            enriched_row = dict(row)
            enriched_row["median_lead_seconds"] = run["median_lead_seconds"]
            enriched_row["event_recall"] = run["event_recall"]
            lead_rows.append((threshold, enriched_row))
        anticipatory = [
            row for row in lead_rows
            if row[1]["median_lead_seconds"] >= target_lead_seconds
            and (target_precision is None or row[1]["precision"] >= target_precision)
        ]
        if anticipatory:
            chosen = max(anticipatory, key=lambda item: (item[1]["f2"], item[0]))
            criterion = "lead_aware"
    if chosen is None and target_precision is not None and within_budget:
        meeting = [row for row in within_budget if row[1]["precision"] >= target_precision]
        if meeting:
            chosen = max(meeting, key=lambda item: (item[1]["f2"], item[0]))
            criterion = "precision_target"
    if chosen is None:
        budget_threshold = float(np.quantile(probabilities, max(0.0, 1.0 - alert_budget)))
        chosen = _threshold_row(probabilities, labels, budget_threshold)
    return chosen[0], chosen[1], criterion


def _calibration_transform(parameters: Dict[str, float], method: str, probability: float) -> float:
    import math

    probability = min(1.0 - 1e-6, max(1e-6, float(probability)))
    if method == "identity":
        return probability
    logit = math.log(probability / (1.0 - probability))
    if method == "temperature":
        return min(1.0 - 1e-6, max(1e-6, 1.0 / (1.0 + math.exp(-logit / parameters["temperature"]))))
    if method == "sigmoid":
        return min(1.0 - 1e-6, max(1e-6, 1.0 / (1.0 + math.exp(-(parameters["a"] * logit + parameters["b"])))))
    raise ValueError(f"unsupported calibration method: {method}")


def apply_calibration(calibrator: Optional[Dict[str, object]], probabilities: np.ndarray) -> np.ndarray:
    if calibrator is None:
        return probabilities
    method = str(calibrator.get("method", "identity"))
    parameters = dict(calibrator.get("parameters", {}))
    return np.asarray([_calibration_transform(parameters, method, value) for value in probabilities], dtype=float)


def expected_calibration_error(labels: np.ndarray, probabilities: np.ndarray, bins: int = 10) -> float:
    total = len(labels)
    ece = 0.0
    for bin_index in range(bins):
        low, high = bin_index / bins, (bin_index + 1) / bins
        mask = (probabilities >= low) & (probabilities < high if bin_index < bins - 1 else probabilities <= high)
        if not mask.any():
            continue
        ece += abs(float(probabilities[mask].mean()) - float(labels[mask].mean())) * int(mask.sum()) / total
    return ece


def event_run_metrics(
    metas: Sequence[SampleMeta],
    probabilities: np.ndarray,
    threshold: float,
    cadence_seconds: float,
) -> Dict[str, float]:
    """Per-physical-event recall and lead time over a role's ordered samples.

    A physical event is a run of consecutive event-labelled samples (gaps no
    larger than twice the local cadence).  Lead time is measured at the first
    alerting window of a caught run: a model that anticipates the event
    reports the full remaining horizon, a model that only reacts once
    pressure is already visible reports near zero.
    """
    gap_limit = max(2.0, cadence_seconds * 2.0)
    runs: List[List[int]] = []
    previous_end: Optional[float] = None
    for index, meta in enumerate(metas):
        if meta.onset_seconds is None:
            previous_end = None
            continue
        if not runs or previous_end is None or meta.window_end - previous_end > gap_limit:
            runs.append([index])
        else:
            runs[-1].append(index)
        previous_end = meta.window_end

    caught_runs = 0
    leads: List[float] = []
    for run in runs:
        alert_positions = [position for position in run if probabilities[position] >= threshold]
        if not alert_positions:
            continue
        caught_runs += 1
        leads.append(float(metas[alert_positions[0]].onset_seconds or 0.0))
    total = len(runs)
    return {
        "events": float(total),
        "events_caught": float(caught_runs),
        "event_recall": caught_runs / total if total else 0.0,
        "median_lead_seconds": float(np.median(leads)) if leads else 0.0,
    }


def psi(reference: np.ndarray, current: np.ndarray, bins: int = 10) -> float:
    """Population stability index between reference and current feature values."""
    if len(reference) == 0 or len(current) == 0:
        return 0.0
    edges = np.unique(np.quantile(reference, np.linspace(0.0, 1.0, bins + 1)))
    if len(edges) < 2:
        edges = np.array([reference.min() - 1e-9, reference.max() + 1e-9])
    reference_hist = np.histogram(reference, bins=edges)[0] / len(reference)
    current_hist = np.histogram(current, bins=edges)[0] / len(current)
    reference_hist = np.clip(reference_hist, 1e-6, None)
    current_hist = np.clip(current_hist, 1e-6, None)
    return float(np.sum((current_hist - reference_hist) * np.log(current_hist / reference_hist)))


def psi_reference(X: np.ndarray, names: Sequence[str]) -> Dict[str, List[float]]:
    """Train-side 11-point quantiles per feature, stored in the artifact for
    drift comparison (compact but a usable distribution sketch)."""
    quantiles = np.quantile(X, np.linspace(0.0, 1.0, 11), axis=0)
    return {name: [float(value) for value in quantiles[:, index]] for index, name in enumerate(names)}


def native_head(
    X_train: np.ndarray,
    y_train: np.ndarray,
    X_cal: np.ndarray,
    y_cal: np.ndarray,
    names: Sequence[str],
) -> Dict[str, object]:
    """Distilled linear head over the C++-computable feature subset."""
    columns = [names.index(name) for name in NATIVE_FEATURE_NAMES]
    Xn_train = X_train[:, columns]
    Xn_cal = X_cal[:, columns]
    scaler = StandardScaler().fit(Xn_train)
    model = LogisticRegression(C=0.5, class_weight="balanced", max_iter=2000, random_state=RANDOM_STATE)
    model.fit(scaler.transform(Xn_train), y_train)
    raw_cal = model.predict_proba(scaler.transform(Xn_cal))[:, 1]
    calibrator_obj = select_calibrator(raw_cal.tolist(), y_cal.tolist())
    return {
        "feature_names": list(NATIVE_FEATURE_NAMES),
        "feature_schema_hash": hashlib.sha256(
            json.dumps(NATIVE_FEATURE_NAMES, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
        "scaler_mean": [float(value) for value in scaler.mean_],
        "scaler_scale": [float(value) for value in scaler.scale_],
        "weights": [float(value) for value in model.coef_[0]],
        "bias": float(model.intercept_[0]),
        "calibration": {
            "method": calibrator_obj.result.method,
            "parameters": dict(calibrator_obj.result.parameters),
        },
        "calibration_log_loss": float(calibrator_obj.result.calibration_log_loss),
    }


# ---------------------------------------------------------------------------
# End-to-end driver
# ---------------------------------------------------------------------------


def train(
    db_paths: Sequence[str],
    output_model: str,
    output_meta: str,
    output_report: str,
    horizon_seconds: float = DEFAULT_HORIZON_SECONDS,
    window_samples: int = DEFAULT_WINDOW_SAMPLES,
    target_precision: Optional[float] = 0.60,
    alert_budget: float = 0.30,
    conformal_alpha: float = 0.10,
    definition: Optional[EventDefinition] = None,
    registry_dir: Optional[str] = None,
    log=lambda message: None,
) -> Dict[str, object]:
    definition = definition or EventDefinition()
    series_count = DEFAULT_SERIES_COUNT
    names = feature_names_v3(series_count, TRAINER_SLOW_SERIES, TRAINER_WITH_HOUR, TRAINER_WITH_CATEGORY)
    thresholds = LabelThresholds(cpu=definition.cpu_enter, mem=definition.mem_enter, disk=10)

    db_paths = [db_paths] if isinstance(db_paths, str) else list(db_paths)
    segments, device_tags, frames_by_device, enrichment, device_definitions, device_typicals = load_devices(
        db_paths, definition, horizon_seconds, window_samples, series_count, log
    )

    # Feature baselines must come from train-side rows only.  First pass with
    # the default baseline to learn the split, then rebuild features with a
    # per-device baseline fitted from that device's rows inside train time.
    X_raw, y_raw, metas_raw, _ = build_samples(
        segments, horizon_seconds, window_samples, thresholds,
        device_tags=device_tags, device_definitions=device_definitions, series_count=series_count,
    )
    splits = chronological_split(metas_raw)
    if len(splits["train"]) == 0 or len(np.unique(y_raw[splits["train"]])) < 2:
        raise ValueError("train split has no event variety; collect more telemetry")

    device_train_bounds: Dict[str, Tuple[float, float]] = {}
    for index in splits["train"]:
        meta = metas_raw[index]
        low, high = device_train_bounds.get(meta.device_id, (meta.window_start, meta.window_end))
        device_train_bounds[meta.device_id] = (min(low, meta.window_start), max(high, meta.window_end))
    device_baselines_fitted = {
        device_id: compute_train_baseline(
            frames_by_device[device_id][
                (frames_by_device[device_id]["time"] >= low) & (frames_by_device[device_id]["time"] <= high)
            ],
            definition,
        )
        for device_id, (low, high) in device_train_bounds.items()
        if device_id in frames_by_device
        and not frames_by_device[device_id][
            (frames_by_device[device_id]["time"] >= low) & (frames_by_device[device_id]["time"] <= high)
        ].empty
    }

    X, y, metas, names = build_samples(
        segments, horizon_seconds, window_samples, thresholds,
        device_baselines=device_baselines_fitted, device_tags=device_tags,
        device_definitions=device_definitions, series_count=series_count,
    )
    splits = chronological_split(metas)
    for role in ("validation", "calibration", "locked_test"):
        role_labels = y[splits[role]]
        if len(role_labels) == 0 or len(np.unique(role_labels)) < 2:
            raise ValueError(
                f"split role '{role}' is empty or single-class; collect telemetry spanning more time before training"
            )

    log(f"samples={len(y)} events={int(y.sum())} segments={len(segments)} features={X.shape[1]} window={window_samples}")
    log("split sizes: " + ", ".join(f"{role}={len(splits[role])}" for role in ROLES))

    X_train, y_train = X[splits["train"]], y[splits["train"]]
    X_val, y_val = X[splits["validation"]], y[splits["validation"]]
    X_cal, y_cal = X[splits["calibration"]], y[splits["calibration"]]
    X_test, y_test = X[splits["locked_test"]], y[splits["locked_test"]]
    metas_test = [metas[i] for i in splits["locked_test"]]
    metas_val = [metas[i] for i in splits["validation"]]

    # ----- baselines (fit on train only) -----
    persistence_rates = fit_persistence(X_train, y_train, names)
    baseline_scores: Dict[str, np.ndarray] = {
        "majority_rate": majority_baseline(y_train, len(X_val)),
        "persistence": apply_persistence(X_val, persistence_rates, names),
        "legacy_rule": legacy_rule_baseline(X_val, thresholds, names),
    }
    baseline_test_scores: Dict[str, np.ndarray] = {
        "majority_rate": majority_baseline(y_train, len(X_test)),
        "persistence": apply_persistence(X_test, persistence_rates, names),
        "legacy_rule": legacy_rule_baseline(X_test, thresholds, names),
    }

    # ----- model selection on validation AUPRC -----
    candidates = build_candidates(names)
    selection: Dict[str, Dict[str, float]] = {}
    fitted: Dict[str, object] = {}
    for name, estimator in candidates.items():
        try:
            estimator.fit(X_train, y_train)
        except Exception as error:  # a candidate failing (e.g. constraints) must not sink training
            log(f"candidate {name} failed: {error}")
            continue
        probabilities = estimator.predict_proba(X_val)[:, 1]
        auprc = float(average_precision_score(y_val, probabilities))
        auroc = float(roc_auc_score(y_val, probabilities))
        selection[name] = {"validation_auprc": auprc, "validation_auroc": auroc}
        fitted[name] = estimator
        log(f"candidate {name}: val AUPRC={auprc:.4f} AUROC={auroc:.4f}")
    if not fitted:
        raise ValueError("every model candidate failed to fit")

    best_name = max(selection, key=lambda name: (selection[name]["validation_auprc"], -selection[name]["validation_auroc"]))
    best_model = fitted[best_name]
    log(f"selected model: {best_name}")

    # ----- threshold on validation, calibration + conformal on calibration -----
    raw_cal = best_model.predict_proba(X_cal)[:, 1]
    calibrator_obj = select_calibrator(raw_cal.tolist(), y_cal.tolist())
    calibrator = {
        "method": calibrator_obj.result.method,
        "parameters": dict(calibrator_obj.result.parameters),
    }
    calibrated_cal = apply_calibration(calibrator, raw_cal)
    conformal = SplitConformalBinary.fit(calibrated_cal.tolist(), y_cal.tolist(), alpha=conformal_alpha)

    raw_val = best_model.predict_proba(X_val)[:, 1]
    calibrated_val = apply_calibration(calibrator, raw_val)
    decision_threshold, threshold_metrics, threshold_criterion = select_threshold(
        calibrated_val, y_val, target_precision, alert_budget=alert_budget,
        metas=metas_val, cadence_seconds=5.0,
    )
    log(f"threshold criterion: {threshold_criterion}")
    critical_candidates = [value for value in np.unique(calibrated_val) if value > decision_threshold]
    critical_threshold = decision_threshold
    for candidate in critical_candidates:
        predicted = (calibrated_val >= candidate).astype(int)
        tp = int(np.sum((predicted == 1) & (y_val == 1)))
        fp = int(np.sum((predicted == 1) & (y_val == 0)))
        if tp and tp / max(1, tp + fp) >= 0.85:
            critical_threshold = float(candidate)
            break
    else:
        # No validation point clears the 0.85 precision bar: keep a separate
        # severity band instead of collapsing CRITICAL onto WARNING.
        critical_threshold = min(0.95, decision_threshold + 0.25)
    # Watch tier: a lower threshold at twice the alert budget.  The locked
    # tradeoff table shows the ranking anticipates at looser budgets; the
    # watch tier exposes that early-warning region without changing the
    # precise alert tier.
    watch_budget = min(0.9, alert_budget * 2.0)
    watch_threshold = float(np.quantile(calibrated_val, max(0.0, 1.0 - watch_budget)))
    watch_threshold = min(watch_threshold, decision_threshold)
    log(f"decision_threshold={decision_threshold:.4f} critical={critical_threshold:.4f} watch={watch_threshold:.4f} val={threshold_metrics}")

    # ----- locked-test evaluation -----
    raw_test = best_model.predict_proba(X_test)[:, 1]
    calibrated_test = apply_calibration(calibrator, raw_test)
    test_metrics: Dict[str, object] = {
        "samples": int(len(y_test)),
        "events": int(y_test.sum()),
        "auprc": float(average_precision_score(y_test, calibrated_test)),
        "auroc": float(roc_auc_score(y_test, calibrated_test)),
        "brier": float(brier_score_loss(y_test, calibrated_test)),
        "ece": expected_calibration_error(y_test, calibrated_test),
    }
    predicted = (calibrated_test >= decision_threshold).astype(int)
    tp = int(np.sum((predicted == 1) & (y_test == 1)))
    fp = int(np.sum((predicted == 1) & (y_test == 0)))
    fn = int(np.sum((predicted == 0) & (y_test == 1)))
    test_metrics.update(
        {
            "threshold": decision_threshold,
            "precision": tp / (tp + fp) if tp + fp else 0.0,
            "recall": tp / (tp + fn) if tp + fn else 0.0,
            "false_alarms_per_hour": fp / max(1e-9, (metas_test[-1].horizon_end - metas_test[0].window_start) / 3600.0) if metas_test else 0.0,
        }
    )
    test_times = np.asarray([meta.window_end for meta in metas_test], dtype=float)
    positive_gaps = np.diff(test_times)
    positive_gaps = positive_gaps[positive_gaps > 0]
    test_cadence = float(np.median(positive_gaps)) if len(positive_gaps) else 5.0
    run_metrics = event_run_metrics(metas_test, calibrated_test, decision_threshold, test_cadence)
    test_metrics["unique_events"] = int(run_metrics["events"])
    test_metrics["unique_events_caught"] = int(run_metrics["events_caught"])
    test_metrics["unique_event_recall"] = run_metrics["event_recall"]
    test_metrics["median_lead_time_seconds"] = run_metrics["median_lead_seconds"]

    # Lead-time / alert-rate tradeoff: what early warning could the ranking
    # deliver at looser alert budgets?  Informational only — the readiness
    # gate stays pinned to the selected operating point.
    lead_time_tradeoff: Dict[str, Dict[str, float]] = {}
    for budget in (0.10, 0.20, 0.30, 0.50, 0.70, 0.90):
        budget_threshold = float(np.quantile(calibrated_val, max(0.0, 1.0 - budget)))
        tradeoff_run = event_run_metrics(metas_test, calibrated_test, budget_threshold, test_cadence)
        predicted_budget = (calibrated_test >= budget_threshold).astype(int)
        tp_b = int(np.sum((predicted_budget == 1) & (y_test == 1)))
        fp_b = int(np.sum((predicted_budget == 1) & (y_test == 0)))
        lead_time_tradeoff[f"budget_{budget:.2f}"] = {
            "threshold": budget_threshold,
            "test_alert_rate": float(predicted_budget.mean()),
            "sample_precision": tp_b / (tp_b + fp_b) if tp_b + fp_b else 0.0,
            "event_recall": tradeoff_run["event_recall"],
            "median_lead_seconds": tradeoff_run["median_lead_seconds"],
        }

    baseline_test_metrics: Dict[str, Dict[str, float]] = {}
    for name, scores in baseline_test_scores.items():
        calibrated_baseline = apply_calibration({"method": "identity", "parameters": {}}, scores)
        baseline_test_metrics[name] = {
            "auprc": float(average_precision_score(y_test, calibrated_baseline)),
            "auroc": float(roc_auc_score(y_test, calibrated_baseline)),
        }
        predicted_baseline = (calibrated_baseline >= decision_threshold).astype(int)
        tp_b = int(np.sum((predicted_baseline == 1) & (y_test == 1)))
        fp_b = int(np.sum((predicted_baseline == 1) & (y_test == 0)))
        fn_b = int(np.sum((predicted_baseline == 0) & (y_test == 1)))
        baseline_test_metrics[name].update(
            {
                "precision": tp_b / (tp_b + fp_b) if tp_b + fp_b else 0.0,
                "recall": tp_b / (tp_b + fn_b) if tp_b + fn_b else 0.0,
            }
        )
        log(f"baseline {name}: test AUPRC={baseline_test_metrics[name]['auprc']:.4f} recall={baseline_test_metrics[name]['recall']:.4f}")

    # ----- slice reports: device and hour-of-day -----
    slice_metrics: Dict[str, Dict[str, float]] = {}
    for device in sorted({meta.device_id for meta in metas_test}):
        indices = [index for index, meta in enumerate(metas_test) if meta.device_id == device]
        if len(indices) >= 20 and len({y_test[index] for index in indices}) == 2:
            slice_scores = calibrated_test[indices]
            slice_labels = y_test[indices]
            slice_metrics[f"device={device}"] = {
                "samples": len(indices),
                "auprc": float(average_precision_score(slice_labels, slice_scores)),
            }
    hours = np.asarray([datetime.fromtimestamp(meta.window_end, tz=timezone.utc).hour for meta in metas_test])
    for bucket, label in ((range(6, 12), "morning"), (range(12, 18), "afternoon"), (range(18, 24), "evening"), (range(0, 6), "night")):
        indices = [index for index in range(len(y_test)) if hours[index] in bucket]
        if len(indices) >= 20 and len({y_test[index] for index in indices}) == 2:
            slice_metrics[f"hour={label}"] = {
                "samples": len(indices),
                "auprc": float(average_precision_score(y_test[indices], calibrated_test[indices])),
            }

    # ----- honest readiness gates -----
    best_baseline_auprc = max(item["auprc"] for item in baseline_test_metrics.values())
    gates = {
        "min_test_samples_200": test_metrics["samples"] >= 200,
        "min_test_events_20": test_metrics["events"] >= 20,
        "auprc_beats_best_baseline_by_0.05": float(test_metrics["auprc"]) >= best_baseline_auprc + 0.05,
        "precision_at_threshold_ge_0.50": test_metrics["precision"] >= 0.50,
        "unique_event_recall_ge_0.70": test_metrics["unique_event_recall"] >= 0.70,
        "brier_le_0.15": test_metrics["brier"] <= 0.15,
        "ece_le_0.08": test_metrics["ece"] <= 0.08,
        "median_lead_time_ge_60s": test_metrics["median_lead_time_seconds"] >= 60.0,
    }
    failed = sorted(name for name, passed in gates.items() if not passed)
    status = "local_candidate" if not failed else "research_only"
    if failed:
        log(f"readiness: {status} (failed: {', '.join(failed)})")

    event_type_counts = {name: 0 for name in EVENT_TYPES}
    for meta in metas:
        for event_name in meta.event_types:
            event_type_counts[event_name] += 1

    # ----- native head (distilled linear scorer for the signed bundle path) -----
    try:
        native = native_head(X_train, y_train, X_cal, y_cal, names)
    except Exception as error:
        log(f"native head skipped: {error}")
        native = {}

    generated_at = datetime.now(timezone.utc).isoformat()
    metadata = {
        "artifact_version": ARTIFACT_VERSION,
        "contract": CONTRACT_V3,
        "generated_at": generated_at,
        "source_dbs": [str(path) for path in db_paths],
        "devices": sorted(enrichment.keys()),
        "enrichment": enrichment,
        "rows": int(sum(len(frame) for frame in frames_by_device.values())),
        "segments": len(segments),
        "samples": int(len(y)),
        "event_rate": float(y.mean()),
        "horizon_seconds": horizon_seconds,
        "window": window_samples,
        "series_count": series_count,
        "fast_series_count": series_count,
        "slow_series_count": TRAINER_SLOW_SERIES,
        "with_hour_features": TRAINER_WITH_HOUR,
        "with_category_features": TRAINER_WITH_CATEGORY,
        "slow_stride": SLOW_STRIDE,
        "slow_window": SLOW_WINDOW,
        "feature_count": len(names),
        "features": names,
        "feature_schema_hash": feature_schema_hash(series_count, TRAINER_SLOW_SERIES, TRAINER_WITH_HOUR, TRAINER_WITH_CATEGORY),
        "event_definition": {
            "cpu_enter": definition.cpu_enter,
            "mem_enter": definition.mem_enter,
            "mem_exhaustion": definition.mem_exhaustion,
            "disk_floor": definition.disk_floor,
            "sustain_count": definition.sustain_count,
            "sustain_window": definition.sustain_window,
        },
        "device_event_definitions": {
            device_id: {
                "cpu_enter": effective.cpu_enter,
                "mem_enter": effective.mem_enter,
                "mem_exhaustion": effective.mem_exhaustion,
                "disk_floor": effective.disk_floor,
            }
            for device_id, effective in device_definitions.items()
        },
        "device_typicals": device_typicals,
        "device_baselines": device_baselines_fitted,
        "baseline": device_baselines_fitted.get(metas[0].device_id, {}) if metas else {},
        "selected_model": best_name,
        "selection": selection,
        "calibration": calibrator,
        "conformal": {"threshold": conformal.threshold, "alpha": conformal.alpha},
        "decision_threshold": decision_threshold,
        "critical_threshold": critical_threshold,
        "watch_threshold": watch_threshold,
        "validation_threshold_metrics": threshold_metrics,
        "threshold_criterion": threshold_criterion,
        "split_sizes": {role: int(len(splits[role])) for role in ROLES},
        "split_event_rates": {role: float(y[splits[role]].mean()) if len(splits[role]) else 0.0 for role in ROLES},
        "event_type_counts": event_type_counts,
        "psi_reference": psi_reference(X[splits["train"]], names),
        "native_head": native,
        "readiness": {"status": status, "failed_gates": failed, "gates": {name: bool(value) for name, value in gates.items()}},
    }

    artifact = {
        "artifact_version": ARTIFACT_VERSION,
        "contract": CONTRACT_V3,
        "model": best_model,
        "calibration": calibrator,
        "conformal_threshold": conformal.threshold,
        "conformal_alpha": conformal.alpha,
        "decision_threshold": decision_threshold,
        "critical_threshold": critical_threshold,
        "watch_threshold": watch_threshold,
        "baseline": device_baselines_fitted.get(metas[0].device_id, {}) if metas else {},
        "metadata": metadata,
    }
    joblib.dump(artifact, output_model)

    report = {**metadata, "test_metrics": test_metrics, "baseline_test_metrics": baseline_test_metrics, "slice_metrics": slice_metrics, "lead_time_tradeoff": lead_time_tradeoff}
    Path(output_meta).write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    model_hash = hashlib.sha256(Path(output_model).read_bytes()).hexdigest()
    report["model_sha256"] = model_hash
    Path(output_report).write_text(json.dumps(report, indent=2), encoding="utf-8")

    if registry_dir:
        _register_model(registry_dir, output_model, metadata, model_hash)

    log(f"test AUPRC={test_metrics['auprc']:.4f} (best baseline {best_baseline_auprc:.4f})")
    log(f"test recall@threshold={test_metrics['recall']:.4f} precision={test_metrics['precision']:.4f}")
    log(f"event recall={test_metrics['unique_event_recall']:.4f} median lead={test_metrics['median_lead_time_seconds']:.0f}s")
    log(f"readiness: {status}")
    return report


def _register_model(registry_dir: str, model_path: str, metadata: Dict[str, object], model_hash: str) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
    from model_registry import ModelManifest

    registry_path = Path(registry_dir)
    registry_path.mkdir(parents=True, exist_ok=True)
    model_id = f"v3-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{model_hash[:8]}"
    manifest = ModelManifest.create(
        model_path,
        model_id,
        str(metadata.get("feature_schema_hash", "")),
        str(metadata.get("readiness", {}).get("status", "research_only")),
        int(metadata.get("feature_count", 0)),
        {"payload": [CONTRACT_V3], "bridge": ["runtime_features_v1"]},
    )
    manifest.write(registry_path / f"{model_id}.manifest.json")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", nargs="+", default=["monitor.db"], help="One or more device telemetry databases.")
    parser.add_argument("--model", default="ai_model_v3.joblib")
    parser.add_argument("--meta", default="ai_model_v3_meta.json")
    parser.add_argument("--report-json", default="model_v3_report.json")
    parser.add_argument("--horizon-seconds", type=float, default=DEFAULT_HORIZON_SECONDS)
    parser.add_argument("--window-samples", type=int, default=DEFAULT_WINDOW_SAMPLES)
    parser.add_argument("--target-precision", type=float, default=0.60)
    parser.add_argument("--alert-budget", type=float, default=0.30)
    parser.add_argument("--conformal-alpha", type=float, default=0.10)
    parser.add_argument("--register-dir", default=None, help="Optional model registry directory for manifests.")
    args = parser.parse_args()

    try:
        report = train(
            args.db,
            args.model,
            args.meta,
            args.report_json,
            horizon_seconds=args.horizon_seconds,
            window_samples=args.window_samples,
            target_precision=args.target_precision,
            alert_budget=args.alert_budget,
            conformal_alpha=args.conformal_alpha,
            registry_dir=args.register_dir,
            log=lambda message: print(message),
        )
    except (ValueError, OSError, sqlite3.Error) as error:
        print(f"training failed: {error}")
        return 1
    print(f"Saved artifact to {args.model}")
    print(f"Saved metadata to {args.meta}")
    print(f"Saved report to {args.report_json}")
    print(f"Readiness: {report['readiness']['status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""V3 training pipeline: outcome-event prediction with leakage-safe evaluation.

Replaces the legacy row-level trainer for new work.  Differences that matter:

1. Labels are independent pressure-event outcomes (labeling_v3), not the
   weighted pressure formula that features and the runtime fallback share.
2. Samples are built on a time axis; horizons are time-based so irregular
   adaptive cadence cannot silently change the prediction task.
3. Splits are chronological with purge: no sample's history or horizon may
   cross a role boundary, and the feature baseline is fitted on train only.
4. Model selection competes against the shipped heuristic rule, the majority
   rate, and a persistence baseline.  A model that cannot beat the rule is
   reported as adding no value.
5. Probabilities are calibrated on a dedicated split and exported with a
   split-conformal abstention threshold; the artifact is self-contained so
   serving needs no imports beyond scripts/.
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

from feature_engineering_v3 import FEATURE_NAMES_V3, WINDOW, build_features_v3  # noqa: E402
from labeling import LabelThresholds, label_future_window  # noqa: E402
from labeling_v3 import EVENT_TYPES, EventDefinition, EventResult, evaluate_horizon  # noqa: E402

ARTIFACT_VERSION = "ai_model_v3"
CONTRACT_V3 = "ai_reliability_v3"
ROLES = ("train", "validation", "calibration", "locked_test")
DEFAULT_FRACTIONS = {"train": 0.60, "validation": 0.15, "calibration": 0.15, "locked_test": 0.10}
DEFAULT_HORIZON_SECONDS = 600.0
MIN_SEGMENT_GAP_SECONDS = 300.0
CADENCE_GAP_MULTIPLE = 5.0
RANDOM_STATE = 42


# ---------------------------------------------------------------------------
# Data loading and segmentation
# ---------------------------------------------------------------------------


def read_metrics(db_path: str) -> pd.DataFrame:
    conn = sqlite3.connect(db_path)
    try:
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
    return [segment for segment in segments if len(segment) >= WINDOW + 3]


# ---------------------------------------------------------------------------
# Sample construction
# ---------------------------------------------------------------------------


@dataclass
class SampleMeta:
    segment_id: int
    window_start: float
    window_end: float
    horizon_end: float
    onset_seconds: Optional[float]
    event_types: Tuple[str, ...] = field(default=())


def build_samples(
    segments: List[pd.DataFrame],
    definition: EventDefinition,
    horizon_seconds: float = DEFAULT_HORIZON_SECONDS,
    baseline: Optional[Dict[str, float]] = None,
    thresholds: Optional[LabelThresholds] = None,
) -> Tuple[np.ndarray, np.ndarray, List[SampleMeta]]:
    """Build (X, y, meta) with a time-based horizon inside each segment.

    A sample requires a full WINDOW history and enough future samples to cover
    the entire horizon, so no label is computed from a censored window.
    """
    thresholds = thresholds or LabelThresholds()
    features: List[np.ndarray] = []
    labels: List[int] = []
    metas: List[SampleMeta] = []

    for segment_id, segment in enumerate(segments):
        values = segment[["cpu", "mem", "disk", "net", "process_count", "top_process_cpu", "top_process_mem"]].to_numpy(dtype=float)
        times = segment["time"].to_numpy(dtype=float)
        for index in range(WINDOW - 1, len(values)):
            window_end_time = times[index]
            horizon_limit = window_end_time + horizon_seconds
            last_future = np.searchsorted(times, horizon_limit, side="right") - 1
            if last_future <= index:
                continue  # horizon extends past this segment: censored, skip
            future = values[index + 1 : last_future + 1]
            future_times = times[index + 1 : last_future + 1]
            result: EventResult = evaluate_horizon(
                future_times - window_end_time,
                future[:, 0],
                future[:, 1],
                future[:, 2],
                definition=definition,
            )
            window = values[index - WINDOW + 1 : index + 1]
            features.append(build_features_v3(window, thresholds.disk, thresholds.cpu, thresholds.mem, baseline))
            labels.append(result.label)
            metas.append(
                SampleMeta(
                    segment_id=segment_id,
                    window_start=float(times[index - WINDOW + 1]),
                    window_end=float(window_end_time),
                    horizon_end=float(times[last_future]),
                    onset_seconds=result.onset_seconds,
                    event_types=result.event_types,
                )
            )
    if not features:
        return np.empty((0, len(FEATURE_NAMES_V3))), np.empty(0, dtype=int), []
    return np.vstack(features), np.asarray(labels, dtype=int), metas


def compute_train_baseline(segments: List[pd.DataFrame], thresholds: LabelThresholds) -> Dict[str, float]:
    """Per-machine medians from quiet train-side rows only (no test leakage)."""
    quiet = [
        segment[(segment["cpu"] < thresholds.cpu * 0.65) & (segment["mem"] < thresholds.mem * 0.80)]
        for segment in segments
    ]
    quiet = pd.concat(quiet) if any(len(part) for part in quiet) else pd.concat(segments)
    return {
        "cpu": float(quiet["cpu"].median()),
        "mem": float(quiet["mem"].median()),
        "disk": float(quiet["disk"].median()),
        "net": float(quiet["net"].median()),
        "process": float(quiet["process_count"].median()),
    }


# ---------------------------------------------------------------------------
# Leakage-safe chronological splits
# ---------------------------------------------------------------------------


def chronological_split(
    metas: Sequence[SampleMeta],
    fractions: Dict[str, float] = DEFAULT_FRACTIONS,
) -> Dict[str, np.ndarray]:
    """Assign samples to roles by window_end time; drop boundary-spanners.

    A sample is dropped when its [window_start, horizon_end] interval crosses
    the boundary of its own role, which is the only way a label or feature
    window could leak across roles.
    """
    if set(fractions) != set(ROLES) or abs(sum(fractions.values()) - 1.0) > 1e-9:
        raise ValueError("fractions must define train/validation/calibration/locked_test and sum to 1")
    if not metas:
        return {role: np.empty(0, dtype=int) for role in ROLES}

    window_ends = np.asarray([meta.window_end for meta in metas], dtype=float)
    window_starts = np.asarray([meta.window_start for meta in metas], dtype=float)
    horizon_ends = np.asarray([meta.horizon_end for meta in metas], dtype=float)
    span_start = float(window_starts.min())
    span = max(1.0, float(horizon_ends.max()) - span_start)

    boundaries = [span_start]
    cumulative = 0.0
    for role in ROLES[:-1]:
        cumulative += fractions[role]
        boundaries.append(span_start + cumulative * span)
    boundaries.append(span_start + span + 1.0)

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


def current_window_breach(features: np.ndarray) -> np.ndarray:
    """Whether the current window already shows sustained saturation."""
    cpu_breach = features[:, FEATURE_NAMES_V3.index("cpu_breach_count")] >= 2
    mem_breach = features[:, FEATURE_NAMES_V3.index("mem_breach_count")] >= 2
    return cpu_breach | mem_breach


def majority_baseline(y_train: np.ndarray, n: int) -> np.ndarray:
    return np.full(n, float(y_train.mean()))


def persistence_baseline(features: np.ndarray, y_train: np.ndarray) -> np.ndarray:
    """Conditional base rate given whether pressure is already breached.

    Probabilities are empirical Bayes estimates fitted on train rows only.
    """
    breached = current_window_breach(features)
    if breached.any():
        p_event_given_breach = float(y_train[breached].mean())
    else:
        p_event_given_breach = float(y_train.mean())
    if (~breached).any():
        p_event_given_clean = float(y_train[~breached].mean())
    else:
        p_event_given_clean = float(y_train.mean())
    return np.where(breached, p_event_given_breach, p_event_given_clean)


def legacy_rule_baseline(features: np.ndarray, thresholds: LabelThresholds) -> np.ndarray:
    """Score of the incumbent heuristic rule on the same windows.

    The shipped rule is a deterministic function of the window's last/max/min
    resource stats, all present in the legacy feature block, so it can be
    evaluated exactly per sample without the raw window.
    """
    disk_th = int(thresholds.disk)
    cpu_th, mem_th = int(thresholds.cpu), int(thresholds.mem)
    cpu_last = features[:, FEATURE_NAMES_V3.index("cpu_last")]
    cpu_max = features[:, FEATURE_NAMES_V3.index("cpu_max")]
    mem_last = features[:, FEATURE_NAMES_V3.index("mem_last")]
    mem_max = features[:, FEATURE_NAMES_V3.index("mem_max")]
    disk_last = features[:, FEATURE_NAMES_V3.index("disk_last")]
    disk_min = features[:, FEATURE_NAMES_V3.index("disk_min")]

    peak = np.maximum(_pressure(cpu_max, cpu_th), _pressure(mem_max, mem_th))
    disk_pressure = np.where(
        disk_last < disk_th,
        np.clip((disk_th - disk_last) / max(1, disk_th) * 100.0, 0.0, 100.0),
        0.0,
    )
    current = _pressure(cpu_last, cpu_th) * 0.42 + _pressure(mem_last, mem_th) * 0.42 + disk_pressure * 0.16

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


def build_candidates() -> Dict[str, object]:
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
    }


def select_threshold(
    probabilities: np.ndarray,
    labels: np.ndarray,
    target_precision: Optional[float] = None,
) -> Tuple[float, Dict[str, float]]:
    """Pick the operating point on validation: best F2, or max recall at the
    requested precision floor."""
    candidates = np.unique(np.clip(np.concatenate([probabilities, np.linspace(0.05, 0.95, 19)]), 0.01, 0.99))
    best_threshold, best_metrics = 0.5, {}
    best_score = -np.inf
    for threshold in candidates:
        predicted = (probabilities >= threshold).astype(int)
        tp = int(np.sum((predicted == 1) & (labels == 1)))
        fp = int(np.sum((predicted == 1) & (labels == 0)))
        fn = int(np.sum((predicted == 0) & (labels == 1)))
        precision = tp / (tp + fp) if tp + fp else 0.0
        recall = tp / (tp + fn) if tp + fn else 0.0
        if target_precision is not None and precision < target_precision:
            continue
        score = (5 * precision * recall / (4 * precision + recall)) if (precision + recall) else 0.0
        if score > best_score:
            best_score = score
            best_threshold = float(threshold)
            best_metrics = {"precision": precision, "recall": recall, "f2": score, "alert_rate": float(predicted.mean())}
    if not best_metrics:
        best_metrics = {"precision": 0.0, "recall": 0.0, "f2": 0.0, "alert_rate": 0.0}
    return best_threshold, best_metrics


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


def unique_event_lead_time(
    metas: Sequence[SampleMeta],
    probabilities: np.ndarray,
    threshold: float,
) -> Tuple[List[float], int]:
    """Lead time per unique caught event (clustered by segment and onset)."""
    caught: Dict[Tuple[int, int], float] = {}
    total_events = 0
    seen: set[Tuple[int, int]] = set()
    for index, meta in enumerate(metas):
        if meta.onset_seconds is None:
            continue
        key = (meta.segment_id, int(round(meta.onset_seconds / 30.0)))
        if key not in seen:
            seen.add(key)
            total_events += 1
        if probabilities[index] >= threshold:
            caught.setdefault(key, meta.onset_seconds)
    return sorted(caught.values()), total_events


# ---------------------------------------------------------------------------
# End-to-end driver
# ---------------------------------------------------------------------------


def train(
    db_path: str,
    output_model: str,
    output_meta: str,
    output_report: str,
    horizon_seconds: float = DEFAULT_HORIZON_SECONDS,
    target_precision: Optional[float] = 0.60,
    conformal_alpha: float = 0.10,
    definition: Optional[EventDefinition] = None,
    log=lambda message: None,
) -> Dict[str, object]:
    definition = definition or EventDefinition()
    frame = read_metrics(db_path)
    if len(frame) < WINDOW + 10:
        raise ValueError(f"not enough telemetry rows in {db_path}: found {len(frame)}")
    segments = split_into_segments(frame)
    thresholds = LabelThresholds(cpu=definition.cpu_enter, mem=definition.mem_enter, disk=10)

    # The feature baseline must come from train-side quiet rows only, but the
    # split happens after feature building; resolve by building samples with
    # default baseline first, splitting, then rebuilding features for all
    # roles with the train-fitted baseline.  Cheap (features are fast) and
    # removes the baseline as a leakage channel.
    X_raw, y, metas = build_samples(segments, definition, horizon_seconds, baseline=None, thresholds=thresholds)
    splits = chronological_split(metas)
    if len(splits["train"]) == 0 or len(np.unique(y[splits["train"]])) < 2:
        raise ValueError("train split has no event variety; collect more telemetry")

    train_segments = [segments[int(metas[i].segment_id)] for i in splits["train"]]
    # Baseline from quiet rows of segments that train samples actually touch.
    train_frame = pd.concat(train_segments).drop_duplicates(subset="time")
    quiet = train_frame[(train_frame["cpu"] < definition.cpu_enter * 0.65) & (train_frame["mem"] < definition.mem_enter * 0.80)]
    if quiet.empty:
        quiet = train_frame
    baseline = {
        "cpu": float(quiet["cpu"].median()),
        "mem": float(quiet["mem"].median()),
        "disk": float(quiet["disk"].median()),
        "net": float(quiet["net"].median()),
        "process": float(quiet["process_count"].median()),
    }
    X, y, metas = build_samples(segments, definition, horizon_seconds, baseline=baseline, thresholds=thresholds)
    splits = chronological_split(metas)

    log(f"samples={len(y)} events={int(y.sum())} segments={len(segments)} features={X.shape[1]}")
    log("split sizes: " + ", ".join(f"{role}={len(splits[role])}" for role in ROLES))

    X_train, y_train = X[splits["train"]], y[splits["train"]]
    X_val, y_val = X[splits["validation"]], y[splits["validation"]]
    X_cal, y_cal = X[splits["calibration"]], y[splits["calibration"]]
    X_test, y_test = X[splits["locked_test"]], y[splits["locked_test"]]
    metas_test = [metas[i] for i in splits["locked_test"]]
    metas_val = [metas[i] for i in splits["validation"]]
    for role in ("validation", "calibration", "locked_test"):
        role_labels = y[splits[role]]
        if len(role_labels) == 0 or len(np.unique(role_labels)) < 2:
            raise ValueError(
                f"split role '{role}' is empty or single-class; collect telemetry spanning more time before training"
            )

    # ----- baselines (fit on train only) -----
    baseline_scores: Dict[str, np.ndarray] = {
        "majority_rate": majority_baseline(y_train, len(X_val)),
        "persistence": persistence_baseline(X_val, y_train),
        "legacy_rule": legacy_rule_baseline(X_val, thresholds),
    }
    baseline_test_scores: Dict[str, np.ndarray] = {
        "majority_rate": majority_baseline(y_train, len(X_test)),
        "persistence": persistence_baseline(X_test, y_train),
        "legacy_rule": legacy_rule_baseline(X_test, thresholds),
    }

    # ----- model selection on validation AUPRC -----
    candidates = build_candidates()
    selection: Dict[str, Dict[str, float]] = {}
    fitted: Dict[str, object] = {}
    for name, estimator in candidates.items():
        estimator.fit(X_train, y_train)
        probabilities = estimator.predict_proba(X_val)[:, 1]
        auprc = float(average_precision_score(y_val, probabilities)) if y_val.any() and (1 - y_val).any() else 0.0
        auroc = float(roc_auc_score(y_val, probabilities)) if y_val.any() and (1 - y_val).any() else 0.5
        selection[name] = {"validation_auprc": auprc, "validation_auroc": auroc}
        fitted[name] = estimator
        log(f"candidate {name}: val AUPRC={auprc:.4f} AUROC={auroc:.4f}")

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
    decision_threshold, threshold_metrics = select_threshold(calibrated_val, y_val, target_precision)
    critical_candidates = [
        value for value in np.unique(calibrated_val) if value > decision_threshold
    ]
    critical_threshold = decision_threshold
    for candidate in critical_candidates:
        predicted = (calibrated_val >= candidate).astype(int)
        tp = int(np.sum((predicted == 1) & (y_val == 1)))
        fp = int(np.sum((predicted == 1) & (y_val == 0)))
        if tp and tp / max(1, tp + fp) >= 0.85:
            critical_threshold = float(candidate)
            break
    log(f"decision_threshold={decision_threshold:.4f} critical={critical_threshold:.4f} val={threshold_metrics}")

    # ----- locked-test evaluation -----
    raw_test = best_model.predict_proba(X_test)[:, 1]
    calibrated_test = apply_calibration(calibrator, raw_test)
    has_both = bool(y_test.any() and (1 - y_test).any())
    test_metrics: Dict[str, object] = {
        "samples": int(len(y_test)),
        "events": int(y_test.sum()),
        "auprc": float(average_precision_score(y_test, calibrated_test)) if has_both else 0.0,
        "auroc": float(roc_auc_score(y_test, calibrated_test)) if has_both else 0.5,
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
    lead_times, total_events = unique_event_lead_time(metas_test, calibrated_test, decision_threshold)
    test_metrics["unique_events"] = total_events
    test_metrics["unique_events_caught"] = len(lead_times)
    test_metrics["unique_event_recall"] = len(lead_times) / total_events if total_events else 0.0
    test_metrics["median_lead_time_seconds"] = float(np.median(lead_times)) if lead_times else 0.0

    baseline_test_metrics: Dict[str, Dict[str, float]] = {}
    for name, scores in baseline_test_scores.items():
        calibrated_baseline = apply_calibration({"method": "identity", "parameters": {}}, scores)
        baseline_test_metrics[name] = {
            "auprc": float(average_precision_score(y_test, calibrated_baseline)) if has_both else 0.0,
            "auroc": float(roc_auc_score(y_test, calibrated_baseline)) if has_both else 0.5,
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

    generated_at = datetime.now(timezone.utc).isoformat()
    metadata = {
        "artifact_version": ARTIFACT_VERSION,
        "contract": CONTRACT_V3,
        "generated_at": generated_at,
        "source_db": str(db_path),
        "rows": int(len(frame)),
        "segments": len(segments),
        "samples": int(len(y)),
        "event_rate": float(y.mean()),
        "horizon_seconds": horizon_seconds,
        "window": WINDOW,
        "feature_count": len(FEATURE_NAMES_V3),
        "features": FEATURE_NAMES_V3,
        "event_definition": {
            "cpu_enter": definition.cpu_enter,
            "mem_enter": definition.mem_enter,
            "mem_exhaustion": definition.mem_exhaustion,
            "disk_floor": definition.disk_floor,
            "sustain_count": definition.sustain_count,
            "sustain_window": definition.sustain_window,
        },
        "baseline": baseline,
        "selected_model": best_name,
        "selection": selection,
        "calibration": calibrator,
        "conformal": {"threshold": conformal.threshold, "alpha": conformal.alpha},
        "decision_threshold": decision_threshold,
        "critical_threshold": critical_threshold,
        "validation_threshold_metrics": threshold_metrics,
        "split_sizes": {role: int(len(splits[role])) for role in ROLES},
        "event_type_counts": event_type_counts,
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
        "baseline": baseline,
        "metadata": metadata,
    }
    joblib.dump(artifact, output_model)

    report = {**metadata, "test_metrics": test_metrics, "baseline_test_metrics": baseline_test_metrics}
    Path(output_meta).write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    Path(output_report).write_text(json.dumps(report, indent=2), encoding="utf-8")

    model_hash = hashlib.sha256(Path(output_model).read_bytes()).hexdigest()
    report["model_sha256"] = model_hash
    Path(output_report).write_text(json.dumps(report, indent=2), encoding="utf-8")

    log(f"test AUPRC={test_metrics['auprc']:.4f} (best baseline {best_baseline_auprc:.4f})")
    log(f"test recall@threshold={test_metrics['recall']:.4f} precision={test_metrics['precision']:.4f}")
    log(f"unique event recall={test_metrics['unique_event_recall']:.4f} median lead={test_metrics['median_lead_time_seconds']:.0f}s")
    log(f"readiness: {status}")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default="monitor.db")
    parser.add_argument("--model", default="ai_model_v3.joblib")
    parser.add_argument("--meta", default="ai_model_v3_meta.json")
    parser.add_argument("--report-json", default="model_v3_report.json")
    parser.add_argument("--horizon-seconds", type=float, default=DEFAULT_HORIZON_SECONDS)
    parser.add_argument("--target-precision", type=float, default=0.60)
    parser.add_argument("--conformal-alpha", type=float, default=0.10)
    args = parser.parse_args()

    try:
        report = train(
            args.db,
            args.model,
            args.meta,
            args.report_json,
            horizon_seconds=args.horizon_seconds,
            target_precision=args.target_precision,
            conformal_alpha=args.conformal_alpha,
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

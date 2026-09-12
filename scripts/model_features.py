from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

import joblib
import numpy as np

from labeling import LABELS, label_to_risk
from feature_engineering_v3 import (
    SERIES_NAMES_V3,
    SLOW_SERIES_NAMES_V3,
    features_from_histories,
    feature_names_v3,
    window_from_runtime_payload,
)

WINDOW = 8
DEFAULT_CPU_TH = 80
DEFAULT_MEM_TH = 85
DEFAULT_DISK_TH = 10

STAT_NAMES = ["last", "mean", "std", "min", "max", "delta", "slope", "range"]
SERIES_NAMES = ["cpu", "mem", "disk", "net", "process", "top_cpu", "top_mem"]
FEATURE_NAMES = [f"{series}_{stat}" for series in SERIES_NAMES for stat in STAT_NAMES] + [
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

DEFAULT_BASELINE = {
    "cpu": 35.0,
    "mem": 55.0,
    "disk": 50.0,
    "net": 0.0,
    "process": 120.0,
}


def load_thresholds(config_path: str) -> Tuple[int, int, int]:
    cpu_th, mem_th, disk_th = DEFAULT_CPU_TH, DEFAULT_MEM_TH, DEFAULT_DISK_TH
    if not os.path.exists(config_path):
        return cpu_th, mem_th, disk_th

    with open(config_path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip().upper()
            value = value.strip()
            try:
                if key == "CPU_THRESHOLD":
                    cpu_th = int(value)
                elif key == "MEM_THRESHOLD":
                    mem_th = int(value)
                elif key == "DISK_THRESHOLD":
                    disk_th = int(value)
            except ValueError:
                pass

    return cpu_th, mem_th, disk_th


def slope(arr: np.ndarray) -> float:
    if len(arr) < 2 or np.allclose(arr, arr[0]):
        return 0.0
    x = np.arange(len(arr), dtype=float)
    return float(np.polyfit(x, arr, 1)[0])


def _stats(a: np.ndarray) -> List[float]:
    return [
        float(a[-1]),
        float(a.mean()),
        float(a.std(ddof=0)),
        float(a.min()),
        float(a.max()),
        float(a[-1] - a[0]),
        slope(a),
        float(a.max() - a.min()),
    ]


def _pressure(value: float, threshold: int) -> float:
    return float(min(100.0, max(0.0, (value / max(1, threshold)) * 100.0)))


def load_model_metadata(model_path: str) -> Dict[str, object]:
    path = Path(model_path)
    candidates = [
        path.with_name(path.stem.replace("_model", "_model_meta") + ".json"),
        path.with_name("ai_model_meta.json"),
    ]
    for candidate in candidates:
        if candidate.exists():
            try:
                return json.loads(candidate.read_text(encoding="utf-8"))
            except Exception:
                return {}
    return {}


def normalize_baseline(baseline: Dict[str, object] | None) -> Dict[str, float]:
    merged = dict(DEFAULT_BASELINE)
    if baseline:
        for key in merged:
            try:
                merged[key] = float(baseline.get(key, merged[key]))
            except Exception:
                pass
    return merged


def build_features(
    window: np.ndarray,
    disk_th: int,
    cpu_th: int = DEFAULT_CPU_TH,
    mem_th: int = DEFAULT_MEM_TH,
    baseline: Dict[str, object] | None = None,
) -> np.ndarray:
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

    return np.array(
        _stats(cpu)
        + _stats(mem)
        + _stats(disk)
        + _stats(net)
        + _stats(proc)
        + _stats(top_cpu)
        + _stats(top_mem)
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
        ],
        dtype=float,
    )


def _validate_history(values: Sequence[float], label: str) -> None:
    if len(values) < WINDOW:
        raise ValueError(f"{label} must contain at least {WINDOW} samples, found {len(values)}.")


def load_runtime_window(input_path: str) -> Tuple[np.ndarray, Dict[str, int]]:
    with open(input_path, "r", encoding="utf-8") as f:
        payload = json.load(f)

    cpu_history = payload.get("cpu_history", [])
    mem_history = payload.get("mem_history", [])
    disk_history = payload.get("disk_history", [])
    net_history = payload.get("net_history", [0.0] * len(cpu_history))
    process_history = payload.get("process_history", [0.0] * len(cpu_history))
    top_cpu_history = payload.get("top_process_cpu_history", [0.0] * len(cpu_history))
    top_mem_history = payload.get("top_process_mem_history", [0.0] * len(cpu_history))

    thresholds = {
        "cpu": int(payload.get("cpu_threshold", DEFAULT_CPU_TH)),
        "mem": int(payload.get("mem_threshold", DEFAULT_MEM_TH)),
        "disk": int(payload.get("disk_threshold", DEFAULT_DISK_TH)),
    }

    _validate_history(cpu_history, "cpu_history")
    _validate_history(mem_history, "mem_history")
    _validate_history(disk_history, "disk_history")

    window = np.column_stack(
        [
            np.asarray(cpu_history[-WINDOW:], dtype=float),
            np.asarray(mem_history[-WINDOW:], dtype=float),
            np.asarray(disk_history[-WINDOW:], dtype=float),
            np.asarray(net_history[-WINDOW:], dtype=float),
            np.asarray(process_history[-WINDOW:], dtype=float),
            np.asarray(top_cpu_history[-WINDOW:], dtype=float),
            np.asarray(top_mem_history[-WINDOW:], dtype=float),
        ]
    )
    return window, thresholds


def diagnose_root_cause(window: np.ndarray, thresholds: Dict[str, int], predicted_class: str) -> Dict[str, object]:
    cpu = float(window[-1, 0])
    mem = float(window[-1, 1])
    disk = float(window[-1, 2])
    net = float(window[-1, 3])
    proc_delta = float(window[-1, 4] - window[0, 4])
    top_cpu = float(window[-1, 5]) if window.shape[1] > 5 else 0.0
    top_mem = float(window[-1, 6]) if window.shape[1] > 6 else 0.0

    candidates: List[tuple[str, float, str]] = []
    if mem >= thresholds["mem"] * 0.95:
        candidates.append(("memory", mem / max(1, thresholds["mem"]), "memory near threshold"))
    if cpu >= thresholds["cpu"] * 0.95:
        candidates.append(("cpu", cpu / max(1, thresholds["cpu"]), "cpu near threshold"))
    if disk <= thresholds["disk"]:
        candidates.append(("disk", (thresholds["disk"] - disk + 1.0) / max(1, thresholds["disk"]), "disk space low"))
    if slope(window[:, 1]) > 0.8:
        candidates.append(("memory", 0.75, "memory rising"))
    if slope(window[:, 0]) > 1.5:
        candidates.append(("cpu", 0.70, "cpu rising"))
    if net > max(1024.0, float(np.median(window[:, 3]) * 2.5)):
        candidates.append(("network", 0.65, "network spike"))
    if proc_delta >= 8:
        candidates.append(("process_count", 0.60, "process count rising"))
    if top_cpu >= 35.0:
        candidates.append(("top_process_cpu", top_cpu / 100.0, "top process cpu pressure"))
    if top_mem >= 700.0:
        candidates.append(("top_process_memory", min(1.0, top_mem / 2000.0), "top process memory pressure"))
    if predicted_class == "RECOVERY":
        candidates.append(("recovery", 0.70, "pressure improving"))

    if not candidates:
        root = "stable" if predicted_class == "NORMAL" else "forecast"
        candidates.append((root, 0.20, "resource pattern stable" if predicted_class == "NORMAL" else "forecast trend elevated"))

    candidates.sort(key=lambda item: item[1], reverse=True)
    primary, score, reason = candidates[0]
    reasons = [item[2] for item in candidates[:3]]
    severity = "critical" if score >= 1.0 or predicted_class == "CRITICAL" else ("warning" if score >= 0.65 else "normal")
    return {
        "primary": primary,
        "severity": severity,
        "score": round(float(min(100.0, score * 100.0)), 4),
        "reason": reason,
        "reasons": reasons,
    }


def _transform_calibrated(parameters: Dict[str, float], method: str, probability: float) -> float:
    """Same math as python/probability_calibration, without importing it.

    The v3 artifact stores plain calibration parameters so serving stays
    self-contained; a unit test pins parity with the training-side module.
    """
    probability = min(1.0 - 1e-6, max(1e-6, float(probability)))
    if method == "identity":
        return probability
    logit = math.log(probability / (1.0 - probability))
    if method == "temperature":
        return min(1.0 - 1e-6, max(1e-6, 1.0 / (1.0 + math.exp(-logit / parameters["temperature"]))))
    if method == "sigmoid":
        return min(1.0 - 1e-6, max(1e-6, 1.0 / (1.0 + math.exp(-(parameters["a"] * logit + parameters["b"])))))
    raise ValueError(f"unsupported calibration method: {method}")


def _conformal_abstain(event_probability: float, threshold: float) -> bool:
    """Split-conformal abstention: neither or both labels fit the set."""
    include_zero = 1.0 - event_probability <= threshold
    include_one = event_probability <= threshold
    return include_zero == include_one


def _map_event_class(
    event_probability: float,
    decision_threshold: float,
    critical_threshold: float,
    window: np.ndarray,
    thresholds: Dict[str, int],
) -> Tuple[str, Dict[str, float]]:
    """Map a binary event probability onto the legacy four-class display."""
    if event_probability >= critical_threshold:
        predicted_class = "CRITICAL"
    elif event_probability >= decision_threshold:
        predicted_class = "WARNING"
    else:
        cpu_slope = float(np.polyfit(np.arange(len(window)), window[:, 0], 1)[0]) if len(window) > 1 else 0.0
        mem_slope = float(np.polyfit(np.arange(len(window)), window[:, 1], 1)[0]) if len(window) > 1 else 0.0
        pressure_now = (
            window[-1, 0] >= thresholds.get("cpu", 80) * 0.80
            or window[-1, 1] >= thresholds.get("mem", 85) * 0.80
        )
        improving = cpu_slope < 0.0 and mem_slope <= 0.0
        predicted_class = "RECOVERY" if pressure_now and improving else "NORMAL"

    warning_mass = event_probability if predicted_class == "WARNING" else 0.0
    critical_mass = event_probability if predicted_class == "CRITICAL" else 0.0
    class_probabilities = {
        "NORMAL": max(0.0, 1.0 - warning_mass - critical_mass),
        "WARNING": warning_mass,
        "CRITICAL": critical_mass,
        "RECOVERY": 0.0,
    }
    return predicted_class, class_probabilities


def _v3_rejection_payload(artifact: Dict[str, object], metadata: Dict[str, object], reason: str) -> Dict[str, object]:
    """Fail-closed payload when the runtime packet cannot serve the artifact.

    Mirrors a conformal abstention: the dashboard sees NORMAL with an
    abstention reason instead of a probability the artifact cannot back.
    """
    return {
        "risk": 0.0,
        "probability": 0.0,
        "event_probability": 0.0,
        "confidence": 0.0,
        "class": "NORMAL",
        "reason": f"artifact_rejected: {reason}",
        "root_cause": {"primary": "unknown", "severity": "normal", "score": 0.0, "reason": reason, "reasons": [reason]},
        "recommended_action": "monitor_only",
        "safe_to_heal": False,
        "conformal_abstain": True,
        "calibrated": False,
        "class_probabilities": {"NORMAL": 100.0, "WARNING": 0.0, "CRITICAL": 0.0, "RECOVERY": 0.0},
        "decision_threshold": float(artifact.get("decision_threshold", 0.5)),
        "critical_threshold": float(artifact.get("critical_threshold", 0.75)),
        "watch_threshold": float(artifact.get("watch_threshold", 0.25)),
        "watch": False,
        "horizon_seconds": metadata.get("horizon_seconds", 600.0),
        "feature_count": 0,
        "drift_alert": bool(metadata.get("drift_alert", False)),
        "model_readiness": metadata.get("readiness", {}).get("status", "unknown") if isinstance(metadata.get("readiness", {}), dict) else "unknown",
        "model_generated_at": metadata.get("generated_at", "unknown"),
        "model_artifact_version": artifact.get("artifact_version", "unknown"),
        "target": "pressure_event_within_horizon",
        "risk_scale": "calibrated_event_probability_percent",
        "rejection_reason": reason,
        "contract": "ai_reliability_v3",
    }


def _expected_feature_config(feature_count: object) -> Tuple[int | None, int, bool, bool]:
    """Map an artifact's feature count to (fast, slow, hour, category).

    Returns (None, 0, False, False) when no known configuration matches;
    callers then fall back to the packet's own shape.
    """
    try:
        count = int(feature_count)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None, 0, False, False
    for category in (False, True):
        for hour in (False, True):
            for slow in (0, len(SLOW_SERIES_NAMES_V3)):
                for fast in range(1, len(SERIES_NAMES_V3) + 1):
                    if len(feature_names_v3(fast, slow, hour, category)) == count:
                        return fast, slow, hour, category
    return None, 0, False, False


def build_v3_prediction_from_payload(artifact: Dict[str, object], payload: Dict[str, object]) -> Dict[str, object]:
    """Compute the v3 prediction payload directly from a runtime packet dict."""
    metadata = artifact.get("metadata", {}) if isinstance(artifact.get("metadata", {}), dict) else {}
    baseline = artifact.get("baseline", {}) if isinstance(artifact.get("baseline", {}), dict) else {}
    calibration = artifact.get("calibration", {"method": "identity", "parameters": {}})
    thresholds = {
        "cpu": int(payload.get("cpu_threshold", 80)),
        "mem": int(payload.get("mem_threshold", 85)),
        "disk": int(payload.get("disk_threshold", 10)),
    }
    expected_series, expected_slow_series, with_hour, with_category = _expected_feature_config(
        metadata.get("feature_count")
    )
    if metadata.get("fast_series_count") is not None:
        expected_series = int(metadata["fast_series_count"])
        expected_slow_series = int(metadata.get("slow_series_count", 0))
        with_hour = bool(metadata.get("with_hour_features", False))
        with_category = bool(metadata.get("with_category_features", False))
    expected_window = int(metadata.get("window", 8)) if metadata else 8
    try:
        window, _ = window_from_runtime_payload(payload, expected_window)
        features = features_from_histories(
            payload,
            thresholds,
            baseline,
            expected_window=expected_window,
            expected_series=expected_series,
            expected_slow_series=expected_slow_series,
            with_hour=with_hour,
            with_category=with_category,
        ).reshape(1, -1)
    except ValueError as error:
        return _v3_rejection_payload(artifact, metadata, str(error))
    expected_features = int(metadata.get("feature_count", features.shape[1])) if metadata else features.shape[1]
    if expected_series is not None and features.shape[1] != expected_features:
        return _v3_rejection_payload(
            artifact, metadata,
            f"artifact expects {expected_features} features, builder produced {features.shape[1]}",
        )

    model = artifact["model"]
    if hasattr(model, "n_jobs"):
        model.n_jobs = 1
    raw_probability = float(model.predict_proba(features)[0][1])
    calibrated = _transform_calibrated(
        dict(calibration.get("parameters", {})),
        str(calibration.get("method", "identity")),
        raw_probability,
    )
    event_probability = min(1.0, max(0.0, calibrated))
    abstain = _conformal_abstain(event_probability, float(artifact.get("conformal_threshold", 1.0)))

    decision_threshold = float(artifact.get("decision_threshold", 0.5))
    critical_threshold = max(decision_threshold, float(artifact.get("critical_threshold", decision_threshold)))
    watch_threshold = min(decision_threshold, float(artifact.get("watch_threshold", decision_threshold * 0.5)))
    watch = event_probability >= watch_threshold
    predicted_class, class_probabilities = _map_event_class(
        event_probability, decision_threshold, critical_threshold, window, thresholds
    )
    if abstain and predicted_class != "NORMAL":
        predicted_class = "NORMAL"
        class_probabilities = {"NORMAL": 1.0, "WARNING": 0.0, "CRITICAL": 0.0, "RECOVERY": 0.0}

    top_prob = max(event_probability, 1.0 - event_probability)
    margin = abs(2.0 * event_probability - 1.0)
    confidence = ((top_prob * 0.72) + (margin * 0.28)) * (0.5 if abstain else 1.0) * 100.0
    risk = event_probability * 100.0

    diagnosis = diagnose_root_cause(window, thresholds, predicted_class)
    if predicted_class == "CRITICAL":
        recommended_action = "prepare_manual_review"
    elif predicted_class == "WARNING":
        recommended_action = "increase_observation"
    else:
        recommended_action = "monitor_only"

    return {
        "risk": round(risk, 4),
        "probability": round(risk, 4),
        "event_probability": round(event_probability, 6),
        "confidence": round(float(confidence), 4),
        "class": predicted_class,
        "reason": ", ".join(diagnosis["reasons"]),
        "root_cause": diagnosis,
        "recommended_action": recommended_action,
        "safe_to_heal": False,
        "conformal_abstain": bool(abstain),
        "watch": bool(watch),
        "watch_threshold": watch_threshold,
        "calibrated": True,
        "class_probabilities": {k: round(v * 100.0, 4) for k, v in class_probabilities.items()},
        "decision_threshold": decision_threshold,
        "critical_threshold": critical_threshold,
        "horizon_seconds": metadata.get("horizon_seconds", 600.0),
        "feature_count": int(features.shape[1]),
        "drift_alert": bool(metadata.get("drift_alert", False)),
        "model_readiness": metadata.get("readiness_status", metadata.get("readiness", {}).get("status", "unknown")) if isinstance(metadata.get("readiness", {}), dict) else "unknown",
        "model_generated_at": metadata.get("generated_at", "unknown"),
        "model_artifact_version": artifact.get("artifact_version", "unknown"),
        "target": "pressure_event_within_horizon",
        "risk_scale": "calibrated_event_probability_percent",
        "contract": "ai_reliability_v3",
    }


def build_prediction_payload_from_model(input_path: str, model: object, metadata: Dict[str, object] | None = None) -> Dict[str, object]:
    if isinstance(model, dict) and model.get("artifact_version") == "ai_model_v3":
        with open(input_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        return build_v3_prediction_from_payload(model, payload)
    window, thresholds = load_runtime_window(input_path)
    metadata = metadata or {}
    baseline = metadata.get("baseline", DEFAULT_BASELINE) if isinstance(metadata, dict) else DEFAULT_BASELINE
    features = build_features(window, thresholds["disk"], thresholds["cpu"], thresholds["mem"], baseline).reshape(1, -1)
    if hasattr(model, "n_jobs"):
        model.n_jobs = 1

    if not hasattr(model, "predict_proba"):
        raw = float(model.predict(features)[0])
        probability = max(0.0, min(100.0, raw * 100.0))
        predicted_class = "WARNING" if probability >= 55.0 else "NORMAL"
        confidence = 55.0
        class_probabilities = {label: 0.0 for label in LABELS}
    else:
        probabilities = model.predict_proba(features)[0]
        classes = [int(value) for value in getattr(model, "classes_", range(len(probabilities)))]
        class_probabilities = {label: 0.0 for label in LABELS}
        for cls, prob in zip(classes, probabilities):
            if 0 <= cls < len(LABELS):
                class_probabilities[LABELS[cls]] = float(prob)

        predicted_class = max(class_probabilities, key=class_probabilities.get)
        ordered_probs = sorted(class_probabilities.values(), reverse=True)
        top_prob = ordered_probs[0] if ordered_probs else 0.0
        margin = top_prob - (ordered_probs[1] if len(ordered_probs) > 1 else 0.0)
        confidence = ((top_prob * 0.72) + (margin * 0.28)) * 100.0
        probability = sum(class_probabilities[label] * label_to_risk(label) for label in LABELS)

    probability = max(0.0, min(100.0, float(probability)))
    diagnosis = diagnose_root_cause(window, thresholds, predicted_class)
    reason = ", ".join(diagnosis["reasons"])

    safe_to_heal = False
    recommended_action = "monitor_only"
    if predicted_class == "CRITICAL":
        recommended_action = "prepare_manual_review"
    elif predicted_class == "WARNING":
        recommended_action = "increase_observation"

    return {
        "risk": round(probability, 4),
        "probability": round(probability, 4),
        "confidence": round(float(confidence), 4),
        "class": predicted_class,
        "reason": reason,
        "root_cause": diagnosis,
        "recommended_action": recommended_action,
        "safe_to_heal": safe_to_heal,
        "class_probabilities": {k: round(v * 100.0, 4) for k, v in class_probabilities.items()},
        "feature_count": len(FEATURE_NAMES),
        "model_readiness": metadata.get("readiness_status", "unknown") if isinstance(metadata, dict) else "unknown",
        "model_generated_at": metadata.get("generated_at", "unknown") if isinstance(metadata, dict) else "unknown",
        "contract": "ai_reliability_v2",
    }


def build_prediction_payload(input_path: str, model_path: str) -> Dict[str, object]:
    metadata = load_model_metadata(model_path)
    model = joblib.load(model_path)
    return build_prediction_payload_from_model(input_path, model, metadata)


def predict_probability_from_runtime_file(input_path: str, model_path: str) -> float:
    return float(build_prediction_payload(input_path, model_path)["risk"])

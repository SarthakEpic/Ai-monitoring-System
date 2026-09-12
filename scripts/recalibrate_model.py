"""Rolling recalibration and PSI drift check for a trained v3 artifact.

Refits calibration, conformal abstention, and decision thresholds on the most
recent slice of telemetry, then compares the recent feature distribution
against the artifact's train-side PSI reference.  A drift alert is stamped
into the artifact metadata so the serving payload (and the dashboard) can
widen abstention instead of trusting a stale model.

The model itself is never refitted here: recalibration only adjusts the
operating point, which is the safe online operation.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict

import joblib
import numpy as np

import train_model_v3 as trainer
from feature_engineering_v3 import feature_names_v3


def recalibrate(
    db_path: str,
    artifact_path: str,
    output_artifact: str | None = None,
    recent_hours: float = 24.0,
    target_precision: float | None = 0.60,
    alert_budget: float = 0.30,
    conformal_alpha: float = 0.10,
    psi_alert: float = 0.20,
    log=lambda message: None,
) -> Dict[str, object]:
    artifact = joblib.load(artifact_path)
    if not (isinstance(artifact, dict) and artifact.get("artifact_version") == trainer.ARTIFACT_VERSION):
        raise ValueError(f"{artifact_path} is not an {trainer.ARTIFACT_VERSION} artifact")

    metadata = artifact["metadata"]
    names = metadata["features"]
    window_samples = int(metadata.get("window", trainer.DEFAULT_WINDOW_SAMPLES))
    horizon_seconds = float(metadata.get("horizon_seconds", trainer.DEFAULT_HORIZON_SECONDS))
    definition = trainer.EventDefinition(
        cpu_enter=float(metadata["event_definition"]["cpu_enter"]),
        mem_enter=float(metadata["event_definition"]["mem_enter"]),
        mem_exhaustion=float(metadata["event_definition"]["mem_exhaustion"]),
        disk_floor=float(metadata["event_definition"]["disk_floor"]),
    )
    thresholds = trainer.LabelThresholds(cpu=int(definition.cpu_enter), mem=int(definition.mem_enter), disk=10)

    frame = trainer.read_metrics(db_path)
    if frame.empty:
        raise ValueError(f"no telemetry rows in {db_path}")
    cutoff = float(frame["time"].max()) - recent_hours * 3600.0
    recent = frame[frame["time"] >= cutoff]
    if len(recent) < window_samples + 30:
        raise ValueError(f"only {len(recent)} rows in the last {recent_hours}h; not enough to recalibrate")

    qoe = trainer.read_qoe(db_path)
    process = trainer.read_process_samples(db_path)
    enriched, _ = trainer.enrich_frame(recent, qoe, process)
    segments = trainer.split_into_segments(enriched)

    X, y, metas, _ = trainer.build_samples(
        segments, horizon_seconds, window_samples, thresholds,
        device_baselines={"monitor": metadata.get("baseline", {})},
        device_definitions={"monitor": definition},
        series_count=int(metadata.get("series_count", trainer.DEFAULT_SERIES_COUNT)),
    )
    if len(X) < 40 or len(np.unique(y)) < 2:
        raise ValueError("recent slice has too little event variety to recalibrate")

    model = artifact["model"]
    raw = model.predict_proba(X)[:, 1]
    calibrator_obj = trainer.select_calibrator(raw.tolist(), y.tolist())
    calibration = {
        "method": calibrator_obj.result.method,
        "parameters": dict(calibrator_obj.result.parameters),
    }
    calibrated = trainer.apply_calibration(calibration, raw)
    conformal = trainer.SplitConformalBinary.fit(calibrated.tolist(), y.tolist(), alpha=conformal_alpha)
    decision_threshold, threshold_metrics, _criterion = trainer.select_threshold(
        calibrated, y, target_precision, alert_budget=alert_budget
    )

    # Drift: PSI of recent features against the train-side reference sketch.
    # Constant-in-train features carry no drift information via PSI (their
    # reference bins collapse) and are skipped.
    reference = metadata.get("psi_reference", {})
    psis: Dict[str, float] = {}
    for index, name in enumerate(names):
        if name not in reference:
            continue
        values = np.asarray(reference[name], dtype=float)
        if float(np.ptp(values)) < 1e-2:
            # Effectively constant in training: PSI bins collapse and the
            # epsilon floors manufacture phantom drift.
            continue
        psis[name] = trainer.psi(values, X[:, index])
    worst_feature = max(psis, key=psis.get) if psis else "none"
    worst_psi = float(psis[worst_feature]) if psis else 0.0
    mean_psi = float(np.mean(list(psis.values()))) if psis else 0.0
    drift_alert = bool(psis and (worst_psi >= psi_alert or mean_psi >= psi_alert * 0.6))

    metadata["recalibration"] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "recent_hours": recent_hours,
        "recent_rows": int(len(recent)),
        "samples": int(len(X)),
        "event_rate": float(y.mean()),
        "calibration": calibration,
        "conformal": {"threshold": conformal.threshold, "alpha": conformal.alpha},
        "decision_threshold": decision_threshold,
        "threshold_metrics": threshold_metrics,
        "psi": {"worst_feature": worst_feature, "worst": worst_psi, "mean": mean_psi, "alert": psi_alert},
        "drift_alert": drift_alert,
    }
    metadata["drift_alert"] = drift_alert
    artifact["calibration"] = calibration
    artifact["conformal_threshold"] = conformal.threshold
    artifact["decision_threshold"] = decision_threshold

    destination = output_artifact or artifact_path
    joblib.dump(artifact, destination)
    report = dict(metadata["recalibration"])
    Path(str(destination) + ".recalibration.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    log(f"recalibrated on {len(X)} samples ({recent_hours}h): threshold={decision_threshold:.4f}")
    log(f"drift: worst PSI={worst_psi:.4f} ({worst_feature}) mean={mean_psi:.4f} alert={drift_alert}")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True)
    parser.add_argument("--artifact", required=True)
    parser.add_argument("--output-artifact", default=None, help="Write the recalibrated artifact here (default: in place).")
    parser.add_argument("--recent-hours", type=float, default=24.0)
    parser.add_argument("--target-precision", type=float, default=0.60)
    parser.add_argument("--alert-budget", type=float, default=0.30)
    parser.add_argument("--psi-alert", type=float, default=0.20)
    args = parser.parse_args()

    try:
        report = recalibrate(
            args.db,
            args.artifact,
            args.output_artifact,
            recent_hours=args.recent_hours,
            target_precision=args.target_precision,
            alert_budget=args.alert_budget,
            psi_alert=args.psi_alert,
            log=lambda message: print(message),
        )
    except (ValueError, OSError) as error:
        print(f"recalibration failed: {error}")
        return 1
    print(f"drift_alert: {report['drift_alert']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

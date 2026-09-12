"""Build a locked certification package from a v3 model evaluation.

Produces the three inputs certification_runner.py requires:

- locked_episodes.json: one record per physical event run (and per quiet
  stretch) with the boolean fields the frozen scorer validates;
- locked_manifest.json: immutable episode-id manifest with a sha256;
- release_manifest.json: frozen artifact hashes.

Honesty rules inherited from the runner: only CONTROLLED_LAB or better
provenance enters; monitor-only operation means no committed actions, so the
severe-harm/action gates will hold NOT_CERTIFIED until real action evidence
exists.  This script demonstrates the full path and quantifies the gap.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List

import joblib
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

import train_model_v3 as trainer  # noqa: E402


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_package(
    db_path: str,
    artifact_path: str,
    output_dir: str,
    log=lambda message: None,
) -> Dict[str, object]:
    artifact = joblib.load(artifact_path)
    if not (isinstance(artifact, dict) and artifact.get("artifact_version") == trainer.ARTIFACT_VERSION):
        raise ValueError(f"{artifact_path} is not an {trainer.ARTIFACT_VERSION} artifact")
    metadata = artifact["metadata"]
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
    qoe = trainer.read_qoe(db_path)
    process = trainer.read_process_samples(db_path)
    enriched, _ = trainer.enrich_frame(frame, qoe, process)
    segments = [segment for segment in trainer.split_into_segments(enriched) if len(segment) >= window_samples + 3]
    X, y, metas, _ = trainer.build_samples(
        segments, horizon_seconds, window_samples, thresholds,
        device_definitions={Path(db_path).stem or "monitor": definition},
    )
    if not len(X):
        raise ValueError("no samples built from the database")

    model = artifact["model"]
    probabilities = trainer.apply_calibration(artifact["calibration"], model.predict_proba(X)[:, 1])
    threshold = float(artifact["decision_threshold"])

    # Group into physical event runs and quiet stretches, in time order.
    groups: List[List[int]] = []
    current_is_event: List[int] = []
    current_is_quiet: List[int] = []
    for index, meta in enumerate(metas):
        if meta.onset_seconds is not None:
            if current_is_quiet:
                groups.append(current_is_quiet)
                current_is_quiet = []
            current_is_event.append(index)
        else:
            if current_is_event:
                groups.append(current_is_event)
                current_is_event = []
            current_is_quiet.append(index)
    if current_is_event:
        groups.append(current_is_event)
    if current_is_quiet:
        groups.append(current_is_quiet)

    episodes: List[Dict[str, object]] = []
    for group in groups:
        event_group = metas[group[0]].onset_seconds is not None
        alerts = [probabilities[index] >= threshold for index in group]
        detected = bool(event_group and any(alerts))
        # correct: for event groups, detection matches the event; for quiet
        # groups, not alerting is correct (false alarms make it incorrect).
        correct = detected if event_group else not any(alerts)
        first_meta = metas[group[0]]
        episodes.append({
            "episode_id": f"{first_meta.device_id}:{int(first_meta.window_end)}:{len(episodes)}",
            "device_id": first_meta.device_id,
            "label_provenance": "CONTROLLED_LAB" if "lab" in str(db_path) else "WEAK_HEURISTIC",
            "eligible": True,
            "accepted": True,
            "correct": bool(correct),
            "critical_event": bool(event_group),
            "critical_detected": bool(detected),
            "committed_action": False,
            "severe_harm": False,
            "rollback_attempted": False,
            "rollback_succeeded": False,
            "protected_policy_violation": False,
            "support_slice": first_meta.device_id,
            "windows": len(group),
        })

    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    episodes_path = output / "locked_episodes.json"
    episodes_path.write_text(json.dumps(episodes, indent=2), encoding="utf-8")

    episode_ids = [episode["episode_id"] for episode in episodes]
    from locked_split import create_locked_manifest, write_locked_manifest

    manifest_path = output / "locked_manifest.json"
    write_locked_manifest(str(manifest_path), create_locked_manifest(episode_ids))

    release_manifest = {
        "frozen": True,
        "artifact_hashes": {
            "model": _sha256(Path(artifact_path)),
            "episodes": _sha256(episodes_path),
        },
        "model_readiness": metadata.get("readiness", {}).get("status", "research_only"),
    }
    release_path = output / "release_manifest.json"
    release_path.write_text(json.dumps(release_manifest, indent=2), encoding="utf-8")

    detected_events = sum(1 for episode in episodes if episode["critical_detected"])
    log(f"episodes: {len(episodes)} ({sum(1 for e in episodes if e['critical_event'])} event runs)")
    log(f"detected events: {detected_events}")
    log("note: monitor-only operation has no committed actions, so the frozen scorer "
        "will stay NOT_CERTIFIED until measured action evidence exists.")
    return {
        "episodes": str(episodes_path),
        "locked_manifest": str(manifest_path),
        "release_manifest": str(release_path),
        "episode_count": len(episodes),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True)
    parser.add_argument("--artifact", required=True)
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()

    try:
        result = build_package(args.db, args.artifact, args.output_dir, log=lambda message: print(message))
    except (ValueError, OSError) as error:
        print(f"certification package failed: {error}")
        return 1
    for key, value in result.items():
        print(f"{key}: {value}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

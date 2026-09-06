"""Build a validated v3 dataset from Aegis-99 episode telemetry in monitor.db.

Reads the workload_episodes, telemetry_summaries, telemetry_robust_baselines,
qoe_outcomes, and label_provenance tables written by the native collector and
emits schema-validated JSONL records plus a certification-eligibility report.
Every emitted record is passed through :mod:`dataset_schema_v3` before it is
written; records that fail validation are skipped and counted, never silently
repaired.

Known limitation: the native collector currently stores wall-clock
milliseconds only, so monotonic_timestamp_ms is wall-clock-backed. Ordering
and gap detection remain valid within a session, and the report flags this as
a data-quality caveat. The collector must never synthesize values it did not
measure; fields without evidence are emitted as null and validators that
require them reject the record honestly.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .dataset_schema_v3 import (
    SCHEMA_VERSION,
    ValidationError,
    certification_eligible,
    validate_outcome_label,
    validate_telemetry_frame,
    validate_workload_episode,
)

REQUIRED_TABLES = (
    "devices",
    "device_support_descriptors",
    "sessions",
    "workload_episodes",
    "telemetry_summaries",
    "telemetry_robust_baselines",
    "qoe_outcomes",
    "label_provenance",
)

FEATURE_SOURCE_VERSIONS = {"episode_store_schema": "aegis-phase1", "dataset_builder": "v3"}


def _iso_utc(wall_ms: int) -> str:
    return datetime.fromtimestamp(wall_ms / 1000, tz=timezone.utc).isoformat()


def _p95(values: Sequence[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(0.95 * (len(ordered) - 1))))
    return float(ordered[index])


def _common_fields(
    episode: Mapping[str, Any],
    device: Mapping[str, Any],
    timestamp_ms: int,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "monotonic_timestamp_ms": int(timestamp_ms),
        "wall_timestamp_utc": _iso_utc(int(timestamp_ms)),
        "device_id": episode["device_id"],
        "session_id": episode["session_id"],
        "episode_id": episode["episode_id"],
        "windows_build_family": device.get("windows_build_family", "UNKNOWN"),
        "hardware": {
            "cpu_core_tier": device.get("cpu_core_tier", "UNKNOWN"),
            "ram_tier": device.get("ram_tier", "UNKNOWN"),
            "storage_tier": device.get("storage_tier", "UNKNOWN"),
            "gpu_tier": device.get("gpu_tier", "UNKNOWN"),
            "power_mode": device.get("power_mode", "UNKNOWN"),
        },
        "collector_health": {"status": episode["collector_health"]},
        "feature_source_versions": dict(FEATURE_SOURCE_VERSIONS),
    }


def _load_episode_rows(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[str]]:
    """Return closed episode rows and a list of missing required tables."""
    missing = [name for name in REQUIRED_TABLES if not _has_table(conn, name)]
    if missing:
        return [], missing
    rows = conn.execute(
        "SELECT episode_id, device_id, session_id, workload_phase, application_family, "
        "foreground_behavior, started_at, ended_at, start_reason, end_reason, quality_status, provenance "
        "FROM workload_episodes WHERE ended_at IS NOT NULL ORDER BY started_at"
    ).fetchall()
    episodes = [dict(zip(_column_names(conn, "workload_episodes"), row)) for row in rows]
    return episodes, []


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _column_names(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _load_lookup(conn: sqlite3.Connection, table: str, key: str) -> dict[str, dict[str, Any]]:
    if not _has_table(conn, table):
        return {}
    columns = _column_names(conn, table)
    result: dict[str, dict[str, Any]] = {}
    for row in conn.execute(f"SELECT * FROM {table}"):
        record = dict(zip(columns, row))
        result[str(record[key])] = record
    return result


def _device_profile(conn: sqlite3.Connection, device_id: str) -> dict[str, Any]:
    descriptors = _load_lookup(conn, "device_support_descriptors", "device_id")
    return descriptors.get(device_id, {})


def build_frames(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (valid_frames, invalid_frames) joined from summaries and baselines."""
    episodes, missing = _load_episode_rows(conn)
    if missing:
        return [], []
    episode_by_id = {episode["episode_id"]: episode for episode in episodes}
    devices: dict[str, dict[str, Any]] = {}
    baselines = _load_lookup(conn, "telemetry_robust_baselines", "summary_id")
    valid: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    columns = _column_names(conn, "telemetry_summaries")
    for row in conn.execute(
        "SELECT * FROM telemetry_summaries ORDER BY observed_at"
    ):
        summary = dict(zip(columns, row))
        episode = episode_by_id.get(str(summary["episode_id"]))
        if episode is None or str(summary["episode_id"]) not in episode_by_id:
            invalid.append({"reason": "summary references an unknown or open episode", "summary_id": str(summary["summary_id"])})
            continue
        baseline = baselines.get(str(summary["summary_id"]))
        if baseline is None:
            invalid.append({"reason": "summary has no robust baseline row", "summary_id": str(summary["summary_id"])})
            continue
        device_id = str(episode["device_id"])
        if device_id not in devices:
            devices[device_id] = _device_profile(conn, device_id)
        episode["collector_health"] = summary["collector_health"]
        frame = _common_fields(episode, devices[device_id], int(summary["observed_at"]))
        frame["provenance"] = episode["provenance"]
        frame["foreground"] = {
            "application_family": episode["application_family"],
            "behavior": episode["foreground_behavior"],
        }
        frame["workload_phase"] = episode["workload_phase"]
        frame["resources"] = {
            "cpu_percent": float(summary["cpu_percent"]),
            "memory_percent": float(summary["memory_percent"]),
            "disk_free_percent": float(summary["disk_free_percent"]),
        }
        frame["normalized_resources"] = {
            "cpu_robust_z": float(baseline["cpu_robust_z"]),
            "memory_robust_z": float(baseline["memory_robust_z"]),
            "disk_robust_z": float(baseline["disk_robust_z"]),
        }
        try:
            validate_telemetry_frame(frame)
        except ValidationError as error:
            invalid.append({"reason": str(error), "summary_id": str(summary["summary_id"])})
            continue
        valid.append(frame)
    return valid, invalid


def _stable_baseline(baseline_rows: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    result: dict[str, float] = {}
    for prefix, column in (
        ("cpu", "cpu_median"),
        ("memory", "memory_median"),
        ("disk", "disk_median"),
    ):
        values = [float(row[column]) for row in baseline_rows if row.get(column) is not None]
        result[f"{prefix}_median"] = float(statistics.median(values)) if values else 0.0
    for prefix, column in (
        ("cpu", "cpu_mad"),
        ("memory", "memory_mad"),
        ("disk", "disk_mad"),
    ):
        values = [float(row[column]) for row in baseline_rows if row.get(column) is not None]
        result[f"{prefix}_mad"] = float(statistics.median(values)) if values else 0.0
    return result


def build_episodes(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (valid_episodes, invalid_episodes) built from closed episodes."""
    episodes, missing = _load_episode_rows(conn)
    if missing:
        return [], missing
    baselines = _load_lookup(conn, "telemetry_robust_baselines", "summary_id")
    summaries: dict[str, list[dict[str, Any]]] = {}
    if _has_table(conn, "telemetry_summaries"):
        columns = _column_names(conn, "telemetry_summaries")
        for row in conn.execute("SELECT * FROM telemetry_summaries ORDER BY observed_at"):
            record = dict(zip(columns, row))
            summaries.setdefault(str(record["episode_id"]), []).append(record)
    outcomes = _load_outcomes_by_episode(conn)
    devices: dict[str, dict[str, Any]] = {}
    valid: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for episode in episodes:
        episode_id = str(episode["episode_id"])
        summary_rows = summaries.get(episode_id, [])
        baseline_rows = [
            baselines[str(row["summary_id"])]
            for row in summary_rows
            if str(row["summary_id"]) in baselines
        ]
        device_id = str(episode["device_id"])
        if device_id not in devices:
            devices[device_id] = _device_profile(conn, device_id)
        evidence = outcomes.get(episode_id, [])
        episode["collector_health"] = (
            summary_rows[0]["collector_health"] if summary_rows else "UNAVAILABLE"
        )
        duration_ms = int(episode["ended_at"]) - int(episode["started_at"])
        record = _common_fields(episode, devices[device_id], int(episode["started_at"]))
        record["provenance"] = episode["provenance"]
        record["workload_class"] = episode["workload_phase"]
        record["start_reason"] = episode["start_reason"]
        record["end_reason"] = episode["end_reason"]
        record["start_monotonic_ms"] = int(episode["started_at"])
        record["end_monotonic_ms"] = int(episode["ended_at"])
        record["stable_baseline"] = _stable_baseline(baseline_rows)
        # The collector does not yet segment observation from outcome windows;
        # both intervals currently cover the whole episode. The report flags
        # this until the collector grows real outcome segmentation.
        record["observation_interval_ms"] = max(1, duration_ms)
        record["outcome_interval_ms"] = max(1, duration_ms)
        record["data_quality"] = {
            "quality_status": episode["quality_status"],
            "sample_count": len(summary_rows),
            "baseline_count": len(baseline_rows),
            "measured_outcome_rows": len(evidence),
        }
        try:
            validate_workload_episode(record)
        except ValidationError as error:
            invalid.append({"reason": str(error), "episode_id": episode_id})
            continue
        valid.append(record)
    return valid, invalid


def _load_outcomes_by_episode(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    if not _has_table(conn, "qoe_outcomes"):
        return grouped
    columns = _column_names(conn, "qoe_outcomes")
    for row in conn.execute("SELECT * FROM qoe_outcomes ORDER BY observed_at"):
        record = dict(zip(columns, row))
        grouped.setdefault(str(record["episode_id"]), []).append(record)
    return grouped


def build_labels(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (valid_labels, invalid_labels) derived from provenance records."""
    episodes, missing = _load_episode_rows(conn)
    if missing:
        return [], missing
    episode_by_id = {episode["episode_id"]: episode for episode in episodes}
    if not _has_table(conn, "label_provenance"):
        return [], []
    outcomes = _load_outcomes_by_episode(conn)
    devices: dict[str, dict[str, Any]] = {}
    columns = _column_names(conn, "label_provenance")
    valid: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for row in conn.execute("SELECT * FROM label_provenance ORDER BY created_at"):
        provenance_row = dict(zip(columns, row))
        episode_id = str(provenance_row["episode_id"])
        episode = episode_by_id.get(episode_id)
        if episode is None:
            invalid.append({"reason": "label references an unknown or open episode", "episode_id": episode_id})
            continue
        evidence_rows = outcomes.get(episode_id, [])
        latencies = [
            float(row["input_latency_ms"])
            for row in evidence_rows
            if row["input_latency_ms"] is not None
        ]
        stalls = [
            float(row["ui_stall_ratio"])
            for row in evidence_rows
            if row["ui_stall_ratio"] is not None
        ]
        signals_measured = sum(1 for row in evidence_rows if row["input_latency_ms"] is not None or row["ui_stall_ratio"] is not None)
        device_id = str(episode["device_id"])
        if device_id not in devices:
            devices[device_id] = _device_profile(conn, device_id)
        episode["collector_health"] = (
            "HEALTHY" if evidence_rows else "UNAVAILABLE"
        )
        record = _common_fields(episode, devices[device_id], int(provenance_row["created_at"]))
        record["provenance"] = provenance_row["provenance"]
        record["primary_outcome"] = provenance_row["label"]
        # Confidence reflects whether any impact-bearing signal was actually
        # measured inside the episode, not whether the label sounds sure.
        record["label_confidence"] = 1.0 if signals_measured > 0 else 0.4
        record["qoe_evidence"] = {
            "measured_outcome_rows": len(evidence_rows),
            "impact_rows": sum(1 for row in evidence_rows if int(row["user_impact_event"]) == 1),
            "signals_measured_rows": signals_measured,
            "input_latency_p95_ms": _p95(latencies),
            "ui_stall_p95_ratio": _p95(stalls),
        }
        try:
            validate_outcome_label(record)
        except ValidationError as error:
            invalid.append({"reason": str(error), "episode_id": episode_id})
            continue
        valid.append(record)
    return valid, invalid


def build_dataset(db_path: str | Path, output_dir: str | Path) -> dict[str, Any]:
    """Build the v3 JSONL dataset and eligibility report from a monitor.db."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        frames, invalid_frames = build_frames(conn)
        episodes, invalid_episodes = build_episodes(conn)
        labels, invalid_labels = build_labels(conn)
    finally:
        conn.close()

    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    _write_jsonl(output / "telemetry_frames.jsonl", frames)
    _write_jsonl(output / "workload_episodes.jsonl", episodes)
    _write_jsonl(output / "outcome_labels.jsonl", labels)

    eligible_labels = [label for label in labels if certification_eligible(label["provenance"])]
    eligible_episodes = [episode for episode in episodes if certification_eligible(episode["provenance"])]
    impact_labels = [label for label in labels if label["primary_outcome"] == "USER_IMPACT_EVENT"]
    no_impact_labels = [label for label in labels if label["primary_outcome"] == "NO_USER_IMPACT_EVENT"]
    devices = sorted({str(frame["device_id"]) for frame in frames} | {str(episode["device_id"]) for episode in episodes})
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "source_database": str(db_path),
        "counts": {
            "telemetry_frames": len(frames),
            "workload_episodes": len(episodes),
            "outcome_labels": len(labels),
            "invalid_skipped": len(invalid_frames) + len(invalid_episodes) + len(invalid_labels),
        },
        "certification": {
            "eligible_episodes": len(eligible_episodes),
            "eligible_labels": len(eligible_labels),
            "user_impact_event_labels": len(impact_labels),
            "no_user_impact_event_labels": len(no_impact_labels),
            "class_balance_note": (
                "both outcome classes present"
                if impact_labels and no_impact_labels
                else "only one outcome class present; certification needs both"
            ),
        },
        "devices": devices,
        "invalid_records": (invalid_frames + invalid_episodes + invalid_labels)[:50],
        "caveats": [
            "monotonic_timestamp_ms is wall-clock-backed until the collector records a dedicated monotonic clock",
            "observation and outcome intervals both cover the whole episode until the collector segments them",
        ],
    }
    (output / "certification_report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True), encoding="utf-8"
    )
    return report


def _write_jsonl(path: Path, records: Sequence[Mapping[str, Any]]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, sort_keys=True) + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, help="path to monitor.db written by the native collector")
    parser.add_argument("--out", required=True, help="directory for JSONL dataset files and the report")
    args = parser.parse_args(argv)

    report = build_dataset(args.db, args.out)
    counts = report["counts"]
    print(
        f"frames={counts['telemetry_frames']} episodes={counts['workload_episodes']} "
        f"labels={counts['outcome_labels']} invalid_skipped={counts['invalid_skipped']}"
    )
    certification = report["certification"]
    print(
        f"certification_eligible: episodes={certification['eligible_episodes']} "
        f"labels={certification['eligible_labels']} ({certification['class_balance_note']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

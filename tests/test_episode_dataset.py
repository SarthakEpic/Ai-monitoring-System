import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from python.dataset_schema_v3 import (
    validate_outcome_label,
    validate_telemetry_frame,
    validate_workload_episode,
)
from python.episode_dataset import build_dataset  # noqa: E402


SCHEMA = """
CREATE TABLE devices(device_id TEXT PRIMARY KEY, hardware_fingerprint TEXT, platform TEXT, created_at INTEGER, last_seen_at INTEGER);
CREATE TABLE device_support_descriptors(
    device_id TEXT PRIMARY KEY, windows_build_family TEXT, cpu_core_tier TEXT, ram_tier TEXT,
    storage_tier TEXT, gpu_tier TEXT, power_mode TEXT, updated_at INTEGER);
CREATE TABLE sessions(session_id TEXT PRIMARY KEY, device_id TEXT, started_at INTEGER, ended_at INTEGER, app_version TEXT, runtime_mode TEXT);
CREATE TABLE workload_episodes(
    episode_id TEXT PRIMARY KEY, device_id TEXT, session_id TEXT, workload_phase TEXT,
    application_family TEXT, foreground_behavior TEXT, started_at INTEGER, ended_at INTEGER,
    start_reason TEXT, end_reason TEXT, quality_status TEXT, provenance TEXT);
CREATE TABLE telemetry_summaries(
    summary_id TEXT PRIMARY KEY, episode_id TEXT, observed_at INTEGER, cpu_percent REAL,
    memory_percent REAL, disk_free_percent REAL, network_down_kbps REAL, network_up_kbps REAL,
    process_count INTEGER, collector_health TEXT, schema_version INTEGER);
CREATE TABLE telemetry_robust_baselines(
    summary_id TEXT PRIMARY KEY, cpu_median REAL, cpu_mad REAL, cpu_robust_z REAL,
    memory_median REAL, memory_mad REAL, memory_robust_z REAL, disk_median REAL, disk_mad REAL,
    disk_robust_z REAL, sample_count INTEGER, feature_source_version TEXT, missingness_mask TEXT);
CREATE TABLE qoe_outcomes(
    outcome_id TEXT PRIMARY KEY, episode_id TEXT, observed_at INTEGER, app_launch_ms REAL,
    foreground_switch_ms REAL, input_latency_ms REAL, ui_stall_ratio REAL,
    user_impact_event INTEGER NOT NULL DEFAULT 0, collector_health TEXT);
CREATE TABLE label_provenance(
    label_id TEXT PRIMARY KEY, episode_id TEXT, label TEXT, provenance TEXT, created_at INTEGER,
    annotator TEXT, certification_eligible INTEGER);
"""

DEVICE = ("device-1", "Windows 11", "4_LOGICAL", "4GB", "UNKNOWN", "UNKNOWN", "AC", 900)


def baseline(summary_id: str) -> tuple:
    return (summary_id, 40.0, 2.0, 0.5, 50.0, 3.0, -0.25, 20.0, 1.0, 0.75, 1, "v3", "input=0")


class EpisodeDatasetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(tempfile.mkdtemp(prefix="episode_dataset_"))
        self.database = self.directory / "monitor.db"
        conn = sqlite3.connect(self.database)
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO devices VALUES(?,?,?,?,?)", DEVICE[:3] + (900, 900))
        conn.execute("INSERT INTO device_support_descriptors VALUES(?,?,?,?,?,?,?,?)", DEVICE)
        conn.execute(
            "INSERT INTO sessions VALUES(?,?,?,?,?,?)",
            ("session-1", "device-1", 1000, None, "aegis-phase1", "MONITOR_ONLY"),
        )
        # Episode one: closed, measured QoE with one impact row and a label.
        conn.execute(
            "INSERT INTO workload_episodes VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("ep-1", "device-1", "session-1", "ActiveInteraction", "BROWSER", "INTERACTIVE",
             1000, 16000, "INITIAL_OR_CHANGED_CONTEXT", "WORKLOAD_OR_FOREGROUND_CHANGE",
             "HEALTHY", "MEASURED_QOE"),
        )
        conn.execute(
            "INSERT INTO telemetry_summaries VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("sum-1", "ep-1", 2000, 42.0, 53.0, 17.0, 4.0, 2.0, 80, "HEALTHY", 3),
        )
        conn.execute("INSERT INTO telemetry_robust_baselines VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", baseline("sum-1"))
        conn.execute(
            "INSERT INTO qoe_outcomes VALUES(?,?,?,?,?,?,?,?,?)",
            ("qoe-1", "ep-1", 2000, None, None, 400.0, None, 1, "HEALTHY"),
        )
        conn.execute(
            "INSERT INTO label_provenance VALUES(?,?,?,?,?,?,?)",
            ("label-1", "ep-1", "USER_IMPACT_EVENT", "MEASURED_QOE", 16000, "system", 1),
        )
        # Episode two: closed, measured QoE without impact and a clean label.
        conn.execute(
            "INSERT INTO workload_episodes VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("ep-2", "device-1", "session-1", "UserIdle", "BROWSER", "AWAY",
             20000, 40000, "WORKLOAD_OR_FOREGROUND_CHANGE", "SESSION_ENDED",
             "HEALTHY", "MEASURED_QOE"),
        )
        conn.execute(
            "INSERT INTO telemetry_summaries VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("sum-2", "ep-2", 30000, 12.0, 40.0, 30.0, 0.0, 0.0, 80, "HEALTHY", 3),
        )
        conn.execute("INSERT INTO telemetry_robust_baselines VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", baseline("sum-2"))
        conn.execute(
            "INSERT INTO qoe_outcomes VALUES(?,?,?,?,?,?,?,?,?)",
            ("qoe-2", "ep-2", 30000, None, None, 40.0, None, 0, "HEALTHY"),
        )
        conn.execute(
            "INSERT INTO label_provenance VALUES(?,?,?,?,?,?,?)",
            ("label-2", "ep-2", "NO_USER_IMPACT_EVENT", "MEASURED_QOE", 40000, "system", 1),
        )
        # An open episode with a summary: its frame must be skipped, not emitted.
        conn.execute(
            "INSERT INTO workload_episodes VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("ep-open", "device-1", "session-1", "Compilation", "IDE", "INTERACTIVE",
             50000, None, "CHANGED_CONTEXT", "OPEN", "HEALTHY", "MEASURED_QOE"),
        )
        conn.execute(
            "INSERT INTO telemetry_summaries VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("sum-open", "ep-open", 51000, 90.0, 70.0, 5.0, 1.0, 1.0, 90, "HEALTHY", 3),
        )
        conn.execute("INSERT INTO telemetry_robust_baselines VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", baseline("sum-open"))
        conn.commit()
        conn.close()

    def test_builds_validated_dataset_with_eligibility_report(self) -> None:
        output = self.directory / "dataset"
        report = build_dataset(self.database, output)

        self.assertEqual(report["counts"]["telemetry_frames"], 2)
        self.assertEqual(report["counts"]["workload_episodes"], 2)
        self.assertEqual(report["counts"]["outcome_labels"], 2)
        self.assertEqual(report["counts"]["invalid_skipped"], 1)
        self.assertEqual(report["certification"]["eligible_labels"], 2)
        self.assertEqual(report["certification"]["user_impact_event_labels"], 1)
        self.assertEqual(report["certification"]["no_user_impact_event_labels"], 1)
        self.assertEqual(report["certification"]["class_balance_note"], "both outcome classes present")

        frames = [json.loads(line) for line in (output / "telemetry_frames.jsonl").read_text().splitlines()]
        for frame in frames:
            validate_telemetry_frame(frame)

        episodes = [json.loads(line) for line in (output / "workload_episodes.jsonl").read_text().splitlines()]
        for episode in episodes:
            validate_workload_episode(episode)

        labels = [json.loads(line) for line in (output / "outcome_labels.jsonl").read_text().splitlines()]
        for label in labels:
            validate_outcome_label(label)
        by_episode = {label["episode_id"]: label for label in labels}
        self.assertEqual(by_episode["ep-1"]["primary_outcome"], "USER_IMPACT_EVENT")
        self.assertEqual(by_episode["ep-1"]["label_confidence"], 1.0)
        self.assertEqual(by_episode["ep-1"]["qoe_evidence"]["input_latency_p95_ms"], 400.0)
        self.assertEqual(by_episode["ep-1"]["qoe_evidence"]["impact_rows"], 1)
        self.assertEqual(by_episode["ep-2"]["primary_outcome"], "NO_USER_IMPACT_EVENT")

        invalid_reasons = [record["reason"] for record in report["invalid_records"]]
        self.assertTrue(any("unknown or open episode" in reason for reason in invalid_reasons))

    def test_reports_missing_tables_instead_of_failing(self) -> None:
        empty = self.directory / "empty.db"
        conn = sqlite3.connect(empty)
        conn.execute("CREATE TABLE devices(device_id TEXT PRIMARY KEY)")
        conn.commit()
        conn.close()
        output = self.directory / "empty-dataset"
        report = build_dataset(empty, output)
        self.assertEqual(report["counts"]["telemetry_frames"], 0)
        self.assertEqual(report["counts"]["workload_episodes"], 0)
        self.assertEqual(report["counts"]["outcome_labels"], 0)


if __name__ == "__main__":
    unittest.main()

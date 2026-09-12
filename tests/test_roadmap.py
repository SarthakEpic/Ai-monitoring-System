"""Roadmap execution tests: serving modes, recalibration, promotion,
certification, and labeler-vs-ground-truth validation."""

import json
import socket
import sqlite3
import sys
import threading
import unittest
from pathlib import Path

import joblib
import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "python"))

import generate_lab_data  # noqa: E402
import inference_service  # noqa: E402
import promotion_evidence  # noqa: E402
import train_model_v3  # noqa: E402
from labeling_v3 import EventDefinition, evaluate_horizon  # noqa: E402

TEST_ROOT = Path(__file__).resolve().parent / ".test_tmp_roadmap"

_ARTIFACT_CACHE: dict = {}


def get_trained_artifact(db_path: Path, model_path: Path):
    """Train once per test session and cache the report."""
    key = str(model_path)
    if key not in _ARTIFACT_CACHE:
        train_model_v3.train(
            str(db_path), str(model_path), str(model_path) + ".meta.json", str(model_path) + ".report.json",
            horizon_seconds=120.0, log=lambda message: None,
        )
    return _ARTIFACT_CACHE.setdefault(key, joblib.load(str(model_path)))


class SocketServingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        TEST_ROOT.mkdir(exist_ok=True)
        cls.db_path = TEST_ROOT / "roadmap.db"
        cls.model_path = TEST_ROOT / "roadmap_model.joblib"
        _write_synthetic_db(cls.db_path)
        get_trained_artifact(cls.db_path, cls.model_path)
        cls.port = _free_port()
        cls.thread = threading.Thread(
            target=inference_service.serve_socket,
            args=(cls.model_path, "127.0.0.1", cls.port, 0.05),
            daemon=True,
        )
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        if TEST_ROOT.exists():
            import shutil

            shutil.rmtree(TEST_ROOT)

    def test_socket_round_trip(self):
        payload = {
            "window": 32,
            "cpu_threshold": 80, "mem_threshold": 85, "disk_threshold": 10,
            "cpu_history": [50 + i for i in range(32)],
            "mem_history": [60 + i * 0.5 for i in range(32)],
            "disk_history": [60.0] * 32,
            "net_history": [10.0] * 32,
            "process_history": [150.0] * 32,
            "top_process_cpu_history": [5.0] * 32,
            "top_process_mem_history": [100.0] * 32,
            "input_latency_history": [1.0] * 32,
            "io_history": [50.0] * 32,
            "slow_cpu_history": [50.0 + (i % 8) * 0.5 for i in range(48)],
            "slow_mem_history": [62.0 + (i % 10) * 0.4 for i in range(48)],
            "local_hour": 9.25,
            "top_process_category": "BROWSER_CHILD",
        }
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as conn:
            conn.sendall(json.dumps(payload).encode("utf-8") + b"\n")
            buffer = b""
            while not buffer.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buffer += chunk
        result = json.loads(buffer.decode("utf-8"))
        self.assertEqual(result["contract"], "ai_reliability_v3")
        self.assertIn("conformal_abstain", result)
        self.assertTrue(0.0 <= result["risk"] <= 100.0)
        self.assertFalse(result["safe_to_heal"])


class RecalibrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        TEST_ROOT.mkdir(exist_ok=True)
        cls.db_path = TEST_ROOT / "roadmap.db"
        cls.model_path = TEST_ROOT / "recal_model.joblib"
        _write_synthetic_db(cls.db_path)
        get_trained_artifact(cls.db_path, cls.model_path)

    @classmethod
    def tearDownClass(cls):
        if TEST_ROOT.exists():
            import shutil

            shutil.rmtree(TEST_ROOT)

    def test_recalibrate_updates_operating_point_and_drift(self):
        from recalibrate_model import recalibrate

        output = TEST_ROOT / "recal_output.joblib"
        report = recalibrate(
            str(self.db_path), str(self.model_path), str(output),
            recent_hours=24 * 365, log=lambda message: None,
        )
        self.assertIn("drift_alert", report)
        self.assertIn("decision_threshold", report)
        self.assertIn("psi", report)
        recalibrated = joblib.load(output)
        self.assertIn("recalibration", recalibrated["metadata"])
        self.assertIn("drift_alert", recalibrated["metadata"])


class PromotionEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        TEST_ROOT.mkdir(exist_ok=True)

    @classmethod
    def tearDownClass(cls):
        if TEST_ROOT.exists():
            import shutil

            shutil.rmtree(TEST_ROOT)

    def test_insufficient_without_rewards(self):
        db_path = TEST_ROOT / "empty_rewards.db"
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE action_rewards (reward REAL, propensity REAL)")
        conn.commit()
        conn.close()
        report = promotion_evidence.evaluate(str(db_path), log=lambda message: None)
        self.assertEqual(report["status"], "INSUFFICIENT")

    def test_ready_with_sufficient_rewards(self):
        db_path = TEST_ROOT / "full_rewards.db"
        rng = np.random.default_rng(7)
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE action_rewards (reward REAL, propensity REAL)")
        rewards = [(float(rng.uniform(0.5, 0.9)), float(rng.uniform(0.8, 1.0))) for _ in range(300)]
        conn.executemany("INSERT INTO action_rewards VALUES (?, ?)", rewards)
        conn.commit()
        conn.close()
        report = promotion_evidence.evaluate(str(db_path), log=lambda message: None)
        self.assertEqual(report["status"], "PROMOTION_EVIDENCE_READY")


class CertificationPackageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        TEST_ROOT.mkdir(exist_ok=True)
        cls.db_path = TEST_ROOT / "roadmap.db"
        cls.model_path = TEST_ROOT / "cert_model.joblib"
        _write_synthetic_db(cls.db_path)
        get_trained_artifact(cls.db_path, cls.model_path)

    @classmethod
    def tearDownClass(cls):
        if TEST_ROOT.exists():
            import shutil

            shutil.rmtree(TEST_ROOT)

    def test_package_runs_through_frozen_scorer(self):
        from build_certification_package import build_package
        from certification_runner import build_report

        package = build_package(
            str(self.db_path), str(self.model_path), str(TEST_ROOT / "cert"), log=lambda message: None
        )
        # The synthetic db has no provenance markers, so the episodes are
        # WEAK_HEURISTIC: the frozen scorer must reject them outright.
        with self.assertRaises(ValueError):
            build_report(
                json.loads(Path(package["episodes"]).read_text(encoding="utf-8")),
                package["locked_manifest"],
                json.loads(Path(package["release_manifest"]).read_text(encoding="utf-8")),
            )

    def test_controlled_lab_provenance_is_accepted_format(self):
        from build_certification_package import build_package
        from certification_runner import POLICY, build_report

        package = build_package(
            str(self.db_path), str(self.model_path), str(TEST_ROOT / "cert_lab"), log=lambda message: None
        )
        episodes = json.loads(Path(package["episodes"]).read_text(encoding="utf-8"))
        for episode in episodes:
            episode["label_provenance"] = "CONTROLLED_LAB"
        Path(package["episodes"]).write_text(json.dumps(episodes, indent=2), encoding="utf-8")
        report = build_report(
            episodes,
            package["locked_manifest"],
            json.loads(Path(package["release_manifest"]).read_text(encoding="utf-8")),
        )
        # Monitor-only operation: no committed actions, so certification
        # must stay NOT_CERTIFIED regardless of detection quality.
        self.assertEqual(report["status"], "NOT_CERTIFIED")
        self.assertIn("no_committed_action_evidence", report["overall"]["failures"])


class LabelerGroundTruthTests(unittest.TestCase):
    """A4: labeling_v3 must reproduce the generator's injected events."""

    @classmethod
    def setUpClass(cls):
        TEST_ROOT.mkdir(exist_ok=True)
        cls.db_path = TEST_ROOT / "ground_truth.db"
        cls.truth_path = TEST_ROOT / "ground_truth.json"
        cls.truth = generate_lab_data.generate(str(cls.db_path), str(cls.truth_path), seed=99)

    @classmethod
    def tearDownClass(cls):
        if TEST_ROOT.exists():
            import shutil

            shutil.rmtree(TEST_ROOT)

    def test_injected_events_are_detected(self):
        import pandas as pd

        frame = train_model_v3.read_metrics(str(self.db_path))
        qoe = train_model_v3.read_qoe(str(self.db_path))
        enriched, _ = train_model_v3.enrich_frame(frame, qoe, None)
        values = enriched[
            ["cpu", "mem", "disk", "net", "process_count", "top_process_cpu", "top_process_mem",
             "input_latency", "io", "page_reads", "qoe_input_measured", "dropped_frames"]
        ].to_numpy(dtype=float)
        times = enriched["time"].to_numpy(dtype=float)
        definition = EventDefinition()
        horizon = 300.0

        detected = 0
        for event in self.truth["events"]:
            found = False
            start_index = int(np.searchsorted(times, event["start_time"] - horizon, side="left"))
            end_index = int(np.searchsorted(times, event["start_time"] + 60.0, side="left"))
            for index in range(max(start_index, 32), min(end_index, len(values) - 1)):
                last = int(np.searchsorted(times, times[index] + horizon, side="right") - 1)
                if last <= index:
                    continue
                result = evaluate_horizon(
                    times[index + 1 : last + 1] - times[index],
                    values[index + 1 : last + 1, 0], values[index + 1 : last + 1, 1], values[index + 1 : last + 1, 2],
                    qoe_input_latency_ms=values[index + 1 : last + 1, 10],
                    qoe_page_reads=values[index + 1 : last + 1, 9],
                    qoe_dropped_frames=values[index + 1 : last + 1, 11],
                    definition=definition,
                )
                if result.is_event:
                    found = True
                    break
            detected += int(found)
        self.assertEqual(detected, len(self.truth["events"]))

    def test_quiet_scenarios_are_not_events(self):
        frame = train_model_v3.read_metrics(str(self.db_path))
        qoe = train_model_v3.read_qoe(str(self.db_path))
        enriched, _ = train_model_v3.enrich_frame(frame, qoe, None)
        values = enriched[
            ["cpu", "mem", "disk", "net", "process_count", "top_process_cpu", "top_process_mem",
             "input_latency", "io", "page_reads", "qoe_input_measured", "dropped_frames"]
        ].to_numpy(dtype=float)
        times = enriched["time"].to_numpy(dtype=float)
        definition = EventDefinition()
        horizon = 300.0

        quiet_rows = 0
        quiet_events = 0
        for scenario in self.truth["scenarios"]:
            if scenario["events"]:
                continue
            mask = (times >= scenario["start_time"]) & (times <= scenario["end_time"] - horizon)
            indices = np.where(mask)[0]
            for index in indices:
                if index < 32:
                    continue
                last = int(np.searchsorted(times, times[index] + horizon, side="right") - 1)
                if last <= index:
                    continue
                result = evaluate_horizon(
                    times[index + 1 : last + 1] - times[index],
                    values[index + 1 : last + 1, 0], values[index + 1 : last + 1, 1], values[index + 1 : last + 1, 2],
                    qoe_input_latency_ms=values[index + 1 : last + 1, 10],
                    qoe_page_reads=values[index + 1 : last + 1, 9],
                    qoe_dropped_frames=values[index + 1 : last + 1, 11],
                    definition=definition,
                )
                quiet_rows += 1
                quiet_events += int(result.is_event)
        self.assertGreater(quiet_rows, 100)
        # The generator's quiet bands must never breach the entry thresholds.
        self.assertEqual(quiet_events, 0)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _write_synthetic_db(db_path: Path) -> None:
    """Alternating quiet/event blocks so every split role sees both classes."""
    rng = np.random.default_rng(42)
    cadence = 5.0
    rows = []
    time = 1_900_000_000
    for cycle in range(8):
        for _ in range(60):
            rows.append(
                (
                    int(time),
                    float(np.clip(rng.normal(25.0, 4.0), 0, 100)),
                    float(np.clip(rng.normal(55.0, 3.0), 0, 100)),
                    60.0,
                    20.0, 1.0, 150, "test.exe", 3.0, 90.0,
                )
            )
            time += cadence
        for step in range(60):
            progress = min(1.0, step / 24.0)
            cpu = 25.0 + (90.0 - 25.0) * progress + rng.normal(0.0, 2.0)
            mem = 55.0 + (88.0 - 55.0) * progress + rng.normal(0.0, 2.0)
            rows.append(
                (
                    int(time),
                    float(np.clip(cpu, 0, 100)),
                    float(np.clip(mem, 0, 100)),
                    60.0,
                    20.0, 1.0, 150, "test.exe", 3.0 + 60.0 * progress, 90.0 + 600.0 * progress,
                )
            )
            time += cadence
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE metrics (
                time INTEGER, cpu REAL, mem REAL, disk REAL,
                net_down_kbps REAL, net_up_kbps REAL,
                process_count INTEGER, top_process TEXT,
                top_process_cpu REAL, top_process_mem REAL
            )
            """
        )
        conn.executemany("INSERT INTO metrics VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        conn.commit()
    finally:
        conn.close()


if __name__ == "__main__":
    unittest.main()

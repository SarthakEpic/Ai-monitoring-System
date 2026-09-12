"""Tests for the v3 predictive pipeline: labeling, features, splits, training, serving."""

import json
import sqlite3
import sys
import unittest
from pathlib import Path

import joblib
import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "python"))

import labeling_v3  # noqa: E402
from feature_engineering_v3 import (  # noqa: E402
    CROSS_FEATURE_NAMES,
    FEATURE_NAMES_V3,
    STAT_NAMES,
    feature_names_v3,
    build_features_v3,
)  # noqa: E402
from labeling_v3 import EventDefinition, evaluate_horizon  # noqa: E402
from model_features import (  # noqa: E402
    _transform_calibrated,
    build_features,
    build_prediction_payload,
)
from probability_calibration import ProbabilityCalibrator, CalibrationResult  # noqa: E402
from train_model_v3 import (  # noqa: E402
    SampleMeta,
    apply_calibration,
    chronological_split,
    event_run_metrics,
    legacy_rule_baseline,
    select_threshold,
    train,
)

TEST_ROOT = Path(__file__).resolve().parent / ".test_tmp_v3"


def make_meta(index: int, segment_id: int, window_start: float, horizon_seconds: float, onset=None) -> SampleMeta:
    window_end = window_start + 40.0
    return SampleMeta(
        segment_id=f"test:seg{segment_id}",
        device_id="test",
        window_start=window_start,
        window_end=window_end,
        horizon_end=window_end + horizon_seconds,
        onset_seconds=onset,
        event_types=("CPU_SATURATED",) if onset is not None else (),
    )


class LabelingV3Tests(unittest.TestCase):
    definition = EventDefinition(cpu_enter=80.0, mem_enter=85.0, mem_exhaustion=95.0, disk_floor=5.0)

    def test_single_spike_is_not_an_event(self):
        times = [0.0, 5.0, 10.0, 15.0, 20.0]
        cpu = [30.0, 95.0, 30.0, 30.0, 30.0]
        result = evaluate_horizon(times, cpu, [50.0] * 5, [60.0] * 5, definition=self.definition)
        self.assertEqual(result.label, 0)
        self.assertEqual(result.event_types, ())

    def test_sustained_breach_is_an_event_with_onset(self):
        times = [0.0, 5.0, 10.0, 15.0, 20.0]
        cpu = [30.0, 85.0, 90.0, 90.0, 90.0]
        result = evaluate_horizon(times, cpu, [50.0] * 5, [60.0] * 5, definition=self.definition)
        self.assertEqual(result.label, 1)
        self.assertIn(labeling_v3.EVENT_CPU_SATURATED, result.event_types)
        self.assertAlmostEqual(result.onset_seconds, 10.0)

    def test_mem_exhaustion_fires_immediately(self):
        times = [0.0, 5.0, 10.0]
        mem = [60.0, 96.0, 96.0]
        result = evaluate_horizon(times, [30.0] * 3, mem, [60.0] * 3, definition=self.definition)
        self.assertEqual(result.label, 1)
        self.assertIn(labeling_v3.EVENT_MEM_EXHAUSTION, result.event_types)

    def test_disk_floor_fires(self):
        times = [0.0, 5.0, 10.0]
        disk = [60.0, 4.0, 4.0]
        result = evaluate_horizon(times, [30.0] * 3, [50.0] * 3, disk, definition=self.definition)
        self.assertEqual(result.label, 1)
        self.assertIn(labeling_v3.EVENT_DISK_EXHAUSTION, result.event_types)

    def test_misaligned_inputs_rejected(self):
        with self.assertRaises(ValueError):
            evaluate_horizon([0.0, 5.0], [30.0], [50.0], [60.0], definition=self.definition)


class FeatureParityTests(unittest.TestCase):
    def test_v3_legacy_block_matches_legacy_builder(self):
        rng = np.random.default_rng(7)
        for _ in range(20):
            window = np.column_stack(
                [rng.normal(loc=scale, scale=5.0, size=8) for scale in (40.0, 70.0, 60.0, 200.0, 120.0, 15.0, 300.0)]
            )
            baseline = {"cpu": 35.0, "mem": 55.0, "disk": 50.0, "net": 0.0, "process": 120.0}
            legacy = build_features(window, 10, 80, 85, baseline)
            v3 = build_features_v3(window, 10, 80, 85, baseline)
            legacy_count = window.shape[1] * len(STAT_NAMES) + len(CROSS_FEATURE_NAMES)
            self.assertEqual(len(v3), len(feature_names_v3(window.shape[1])))
            np.testing.assert_allclose(v3[:legacy_count], legacy, rtol=1e-9, atol=1e-9)
            self.assertTrue(np.all(np.isfinite(v3)))

    def test_non_finite_inputs_are_sanitized(self):
        window = np.full((8, 7), 50.0)
        window[3, 0] = np.inf
        v3 = build_features_v3(window, 10, 80, 85, None)
        self.assertTrue(np.all(np.isfinite(v3)))


class CalibrationParityTests(unittest.TestCase):
    def test_serving_transform_matches_training_module(self):
        rng = np.random.default_rng(11)
        probabilities = rng.uniform(0.01, 0.99, size=50)
        for method, parameters in (
            ("temperature", {"temperature": 1.7}),
            ("sigmoid", {"a": 1.3, "b": -0.2}),
            ("identity", {}),
        ):
            trainer = ProbabilityCalibrator(CalibrationResult(method, parameters, 0.0))
            for value in probabilities:
                expected = trainer.transform(float(value))
                actual = _transform_calibrated(parameters, method, float(value))
                self.assertAlmostEqual(expected, actual, places=12)


class SplitTests(unittest.TestCase):
    def test_roles_are_disjoint_and_boundary_spanners_dropped(self):
        horizon = 600.0
        metas = [make_meta(i, 0, float(i) * 10.0, horizon) for i in range(200)]
        splits = chronological_split(metas)
        all_ids = [index for role in splits.values() for index in role]
        self.assertEqual(len(all_ids), len(set(all_ids)))
        # Every retained sample must fit fully inside its own role band.
        times = [meta.window_end for meta in metas]
        for role, indices in splits.items():
            if indices.size == 0:
                continue
            ends = [times[index] for index in indices]
            other_ends = [times[index] for other_role, other in splits.items() if other_role != role for index in other]
            if other_ends:
                if role == "train":
                    self.assertLessEqual(max(ends), min(other_ends))
                if role == "locked_test":
                    self.assertGreaterEqual(min(ends), max(other_ends))

    def test_invalid_fractions_rejected(self):
        metas = [make_meta(i, 0, float(i), 10.0) for i in range(10)]
        with self.assertRaises(ValueError):
            chronological_split(metas, fractions={"train": 0.5, "validation": 0.2, "calibration": 0.2, "locked_test": 0.2})


class ThresholdTests(unittest.TestCase):
    def test_budget_is_respected_even_when_saturated(self):
        rng = np.random.default_rng(3)
        probabilities = np.where(rng.random(1000) < 0.7, rng.uniform(0.95, 1.0, 1000), rng.uniform(0.0, 0.2, 1000))
        labels = (probabilities > 0.9).astype(int)
        threshold, metrics, _criterion = select_threshold(probabilities, labels, target_precision=0.6, alert_budget=0.30)
        self.assertLessEqual(metrics["alert_rate"], 0.33)

    def test_precision_target_preferred_when_achievable(self):
        probabilities = np.concatenate([np.full(300, 0.95), np.full(700, 0.05)])
        labels = np.concatenate([np.ones(300, dtype=int), np.zeros(700, dtype=int)])
        threshold, metrics, _criterion = select_threshold(probabilities, labels, target_precision=0.9, alert_budget=0.30)
        self.assertGreaterEqual(metrics["precision"], 0.9)


class EventRunTests(unittest.TestCase):
    def test_runs_group_contiguous_events_and_measure_lead(self):
        cadence = 5.0
        metas = []
        # 3 quiet samples, then 5 contiguous event samples (lead 300 down to 280), then 2 quiet.
        for index in range(10):
            onset = 300.0 - index * cadence if 3 <= index < 8 else None
            metas.append(make_meta(index, 0, float(index) * cadence, 600.0, onset=onset))
        probabilities = np.concatenate([np.zeros(4), np.ones(4), np.zeros(2)])
        metrics = event_run_metrics(metas, probabilities, threshold=0.5, cadence_seconds=cadence)
        self.assertEqual(metrics["events"], 1)
        self.assertEqual(metrics["events_caught"], 1)
        self.assertAlmostEqual(metrics["event_recall"], 1.0)
        self.assertAlmostEqual(metrics["median_lead_seconds"], 280.0)

    def test_gap_splits_runs(self):
        cadence = 5.0
        metas = [make_meta(i, 0, float(i) * cadence, 600.0, onset=100.0) for i in range(4)]
        metas.append(make_meta(4, 0, float(4) * cadence + 600.0, 600.0, onset=100.0))
        probabilities = np.ones(5)
        metrics = event_run_metrics(metas, probabilities, threshold=0.5, cadence_seconds=cadence)
        self.assertEqual(metrics["events"], 2)
        self.assertEqual(metrics["events_caught"], 2)


class LegacyModel:
    """Module-level so joblib can pickle it for the legacy-path test."""

    classes_ = np.array([0, 1, 2, 3], dtype=int)

    def predict_proba(self, features):
        return np.array([[0.25, 0.25, 0.25, 0.25]], dtype=float)


class EndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        TEST_ROOT.mkdir(exist_ok=True)
        cls.db_path = TEST_ROOT / "e2e.db"
        _write_synthetic_db(cls.db_path)
        cls.report = train(
            str(cls.db_path),
            str(TEST_ROOT / "e2e_model.joblib"),
            str(TEST_ROOT / "e2e_meta.json"),
            str(TEST_ROOT / "e2e_report.json"),
            horizon_seconds=120.0,
            log=lambda message: None,
        )

    @classmethod
    def tearDownClass(cls):
        if TEST_ROOT.exists():
            import shutil

            shutil.rmtree(TEST_ROOT)

    def test_report_has_full_evaluation(self):
        for key in ("test_metrics", "baseline_test_metrics", "readiness", "selected_model", "split_event_rates"):
            self.assertIn(key, self.report)
        self.assertIn("legacy_rule", self.report["baseline_test_metrics"])
        self.assertIn("auprc", self.report["test_metrics"])

    def test_artifact_serves_v3_payload(self):
        artifact_path = TEST_ROOT / "e2e_model.joblib"
        artifact = joblib.load(artifact_path)
        self.assertEqual(artifact["artifact_version"], "ai_model_v3")

        runtime_path = TEST_ROOT / "runtime_features.json"
        payload = {
            "window": 32,
            "cpu_threshold": 80,
            "mem_threshold": 85,
            "disk_threshold": 10,
            "cpu_history": [55 + (i % 9) for i in range(32)],
            "mem_history": [60 + (i % 7) * 1.5 for i in range(32)],
            "disk_history": [60.0 - (i % 5) * 0.2 for i in range(32)],
            "net_history": [10 + (i % 4) * 30 for i in range(32)],
            "process_history": [140 + (i % 6) for i in range(32)],
            "top_process_cpu_history": [5 + (i % 5) * 9 for i in range(32)],
            "top_process_mem_history": [100 + (i % 8) * 60 for i in range(32)],
            "input_latency_history": [1.0 + (i % 3) * 0.4 for i in range(32)],
            "io_history": [80 + (i % 6) * 40 for i in range(32)],
            "slow_cpu_history": [45.0 + (i % 10) * 0.8 for i in range(48)],
            "slow_mem_history": [60.0 + (i % 12) * 0.5 for i in range(48)],
            "local_hour": 14.5,
            "top_process_category": "USER_APP",
        }
        runtime_path.write_text(json.dumps(payload), encoding="utf-8")
        result = build_prediction_payload(str(runtime_path), str(artifact_path))

        self.assertEqual(result["contract"], "ai_reliability_v3")
        self.assertEqual(result["target"], "pressure_event_within_horizon")
        self.assertTrue(result["calibrated"])
        self.assertIn("conformal_abstain", result)
        self.assertIn("event_probability", result)
        self.assertTrue(0.0 <= result["risk"] <= 100.0)
        self.assertIn(result["class"], {"NORMAL", "WARNING", "CRITICAL", "RECOVERY"})
        self.assertFalse(result["safe_to_heal"])
        self.assertAlmostEqual(sum(result["class_probabilities"].values()), 100.0, places=2)
        self.assertEqual(result["feature_count"], artifact["metadata"]["feature_count"])

    def test_legacy_model_path_unchanged(self):
        runtime_path = TEST_ROOT / "runtime_features.json"
        model_path = TEST_ROOT / "legacy.joblib"
        joblib.dump(LegacyModel(), model_path)
        result = build_prediction_payload(str(runtime_path), str(model_path))
        self.assertEqual(result["contract"], "ai_reliability_v2")


def _write_synthetic_db(db_path: Path) -> None:
    """Alternating quiet/event blocks so every split role sees both classes."""
    rng = np.random.default_rng(42)
    cadence = 5.0
    rows = []
    time = 1_900_000_000
    for cycle in range(8):
        # quiet block: 300 s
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
        # event block: 300 s with a 120 s precursor ramp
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

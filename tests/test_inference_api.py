"""Tests for the HTTP inference API (server/api.py).

Skipped automatically when FastAPI/httpx are not installed so the core test
suite keeps running in minimal environments.
"""

from __future__ import annotations

import unittest

try:
    from fastapi.testclient import TestClient

    import server.api as api

    HAVE_FASTAPI = True
except ImportError:  # pragma: no cover - exercised only in minimal envs
    HAVE_FASTAPI = False


@unittest.skipUnless(HAVE_FASTAPI, "fastapi/httpx not installed")
class InferenceApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(api.app)

    def test_health_reports_model_state(self) -> None:
        res = self.client.get("/health")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["status"], "ok")
        self.assertTrue(body["model_loaded"], "demo artifact should load in a clean checkout")

    def test_example_offers_valid_presets(self) -> None:
        res = self.client.get("/v1/example")
        self.assertEqual(res.status_code, 200)
        presets = res.json()["presets"]
        self.assertTrue({"calm", "rising_pressure", "memory_exhaustion"} <= set(presets))
        for packet in presets.values():
            self.assertGreaterEqual(len(packet["cpu_history"]), 4)

    def test_predict_returns_v3_contract(self) -> None:
        res = self.client.post("/v1/predict", json=api.SMOKE_PACKET)
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body.get("contract"), "ai_reliability_v3")
        self.assertIn(body.get("class"), {"NORMAL", "WARNING", "CRITICAL", "RECOVERY"})
        self.assertIsInstance(body.get("event_probability"), (int, float))
        self.assertIsInstance(body.get("conformal_abstain"), bool)

    def test_predict_accepts_every_preset(self) -> None:
        for name, packet in api.PRESETS.items():
            with self.subTest(preset=name):
                res = self.client.post("/v1/predict", json=packet)
                self.assertEqual(res.status_code, 200, res.text)
                self.assertIn(res.json()["class"], {"NORMAL", "WARNING", "CRITICAL", "RECOVERY"})

    def test_predict_rejects_short_histories(self) -> None:
        packet = dict(api.SMOKE_PACKET, cpu_history=[1, 2], mem_history=[1, 2], disk_history=[1, 2])
        res = self.client.post("/v1/predict", json=packet)
        self.assertEqual(res.status_code, 400)
        self.assertIn("invalid runtime packet", res.json()["detail"])

    def test_predict_rejects_non_object_body(self) -> None:
        res = self.client.post("/v1/predict", json=[1, 2, 3])
        self.assertEqual(res.status_code, 400)

    def test_predict_rejects_malformed_json(self) -> None:
        res = self.client.post(
            "/v1/predict", content=b"{not json", headers={"Content-Type": "application/json"}
        )
        self.assertEqual(res.status_code, 400)

    def test_predict_enforces_token_when_configured(self) -> None:
        api.os.environ["API_TOKEN"] = "secret-token"
        try:
            open_res = self.client.post("/v1/predict", json=api.SMOKE_PACKET)
            self.assertEqual(open_res.status_code, 401)
            good_res = self.client.post(
                "/v1/predict", json=api.SMOKE_PACKET, headers={"X-API-Token": "secret-token"}
            )
            self.assertEqual(good_res.status_code, 200)
        finally:
            api.os.environ.pop("API_TOKEN", None)

    def test_model_info_exposes_readiness(self) -> None:
        res = self.client.get("/v1/model")
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["artifact_version"], "ai_model_v3")
        self.assertIsNotNone(body["readiness"])

    def test_demo_page_served(self) -> None:
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("PredictiveAutoHeal", res.text)


if __name__ == "__main__":
    unittest.main()

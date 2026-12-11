"""HTTP exposure of the weather voucher underwriting actions."""
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from service.application import Application
from service.domain import workflow
from service.http_api import ApiServer


class UnderwritingHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.app = Application(Path(directory.name) / "uw.sqlite", workflow.configure,
                              workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        cls.api = ApiServer(("127.0.0.1", 0), cls.app)
        cls.addClassCleanup(cls.api.server_close)
        worker = Thread(target=cls.api.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join, 2)
        cls.addClassCleanup(cls.api.shutdown)

    def post(self, action, body, headers=None):
        conn = HTTPConnection(*self.api.server_address, timeout=3)
        self.addCleanup(conn.close)
        conn.request("POST", f"/v1/actions/{action}", json.dumps(body).encode("utf-8"),
                     {"Content-Type": "application/json", **(headers or {})})
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_full_underwriting_flow_over_http(self):
        status, body = self.post("register-weather-term", {
            "term": "voucher-good", "kind": "voucher",
            "rules": [{"when": ["both_qualified", "appointment_open"], "payout": 4},
                      {"when": ["exactly_one_expired"], "payout": 2}, {"when": [], "payout": 0}]})
        self.assertEqual(status, 200, body)
        self.post("register-weather-term", {
            "term": "policy-good", "kind": "policy",
            "rules": [{"when": ["both_qualified", "appointment_open"], "payout": 4},
                      {"when": ["exactly_one_expired"], "payout": 2}, {"when": [], "payout": 0}]})
        self.post("register-underwriting-policy",
                  {"policy": "p1", "term": "policy-good", "premium": 1})
        self.post("open-underwriting-desk", {"desk": "d1", "cash": 10})
        batch = {
            "batch": "b1", "desk": "d1",
            "runbook": {"freshness": 20, "query_at": 116, "appointment": [90, 145],
                        "max_cloud_percent": 55, "min_visibility_km10": 32},
            "park_slips": [
                {"id": "P0", "offset": 0, "partners": ["R0", "R1"]},
                {"id": "P1", "offset": 0, "partners": ["R0", "R1"]}],
            "ridge_slips": [
                {"id": "R0", "offset": 0, "partners": ["P0", "P1"]},
                {"id": "R1", "offset": 1, "partners": ["P0", "P1"]}],
            "nights": [
                {"night": "n1",
                 "park_observation": {"observed_at": 96, "cloud_percent": 40, "visibility_km10": 46},
                 "ridge_observation": {"observed_at": 104, "cloud_percent": 48, "visibility_km10": 42}},
                {"night": "n2",
                 "park_observation": {"observed_at": 96, "cloud_percent": 40, "visibility_km10": 46},
                 "ridge_observation": {"observed_at": 104, "cloud_percent": 48, "visibility_km10": 42}}],
            "voucher_terms": ["voucher-good"],
        }
        status, quote = self.post("price-weather-cover", batch)
        self.assertEqual(status, 200)
        self.assertEqual([(tier["premium"], tier["reserve"]) for tier in quote["result"]["tiers"]],
                         [(0, 8), (1, 0)])
        status, order = self.post("sign-underwriting-order",
                                  {"order": "o1", "batch": "b1", "max_premium": 1, "max_reserve": 0,
                                   "preference": "premium"})
        self.assertEqual(status, 200)
        self.assertEqual(order["result"]["policies"], ["p1"])
        status, readback = self.post("read-underwriting-order", {"order": "o1"})
        self.assertEqual(status, 200)
        self.assertEqual(readback["result"]["premium"], 1)
        self.assertEqual(readback["result"]["policies"], ["p1"])

    def test_actions_listing_advertises_underwriting(self):
        conn = HTTPConnection(*self.api.server_address, timeout=3)
        self.addCleanup(conn.close)
        conn.request("GET", "/v1/actions")
        actions = json.loads(conn.getresponse().read())["actions"]
        for name in ("price-weather-cover", "sign-underwriting-order", "receive-pairing-stub",
                     "read-underwriting-order", "open-underwriting-desk"):
            self.assertIn(name, actions)

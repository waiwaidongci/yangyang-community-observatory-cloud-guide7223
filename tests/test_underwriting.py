"""Weather voucher underwriting: matching engine, quotes, signing and stub revaluation."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from service.application import Application
from service.domain import underwriting, workflow
from service.errors import ServiceError


VOUCHER_RULES = [
    {"when": ["both_qualified", "appointment_open"], "payout": 4},
    {"when": ["exactly_one_expired"], "payout": 2},
    {"when": [], "payout": 0},
]
RUNBOOK = {"freshness": 20, "query_at": 116, "appointment": [90, 145],
           "max_cloud_percent": 55, "min_visibility_km10": 32}
OBS96 = {"observed_at": 96, "cloud_percent": 40, "visibility_km10": 46}
OBS104 = {"observed_at": 104, "cloud_percent": 48, "visibility_km10": 42}


class UnderwritingCase(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.app = Application(Path(temporary.name) / "underwriting.sqlite3",
                               workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)

    def call(self, action, data):
        return self.app.dispatch(action, data)[0]

    def expect_error(self, action, data, status, code):
        with self.assertRaises(ServiceError) as caught:
            self.call(action, data)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))

    def register_catalog(self, policy_premium=1, premium_term=None):
        self.call("register-weather-term",
                  {"term": "voucher-good", "kind": "voucher", "rules": VOUCHER_RULES})
        self.call("register-weather-term",
                  {"term": "policy-good", "kind": "policy",
                   "rules": VOUCHER_RULES if premium_term is None else premium_term})
        self.call("register-underwriting-policy",
                  {"policy": "p1", "term": "policy-good", "premium": policy_premium})
        self.call("open-underwriting-desk", {"desk": "d1", "cash": 10})

    def batch(self, **overrides):
        data = {
            "batch": "b1", "desk": "d1", "runbook": RUNBOOK,
            "park_slips": [
                {"id": "P0", "offset": 0, "partners": ["R0", "R1"]},
                {"id": "P1", "offset": 0, "partners": ["R0", "R1"]},
            ],
            "ridge_slips": [
                {"id": "R0", "offset": 0, "partners": ["P0", "P1"]},
                {"id": "R1", "offset": 1, "partners": ["P0", "P1"]},
            ],
            "nights": [
                {"night": "n1", "park_observation": OBS96, "ridge_observation": OBS104},
                {"night": "n2", "park_observation": OBS96, "ridge_observation": OBS104},
            ],
            "voucher_terms": ["voucher-good"],
        }
        data.update(overrides)
        return data

    def quote(self, **overrides):
        return self.call("price-weather-cover", self.batch(**overrides))


class EngineTests(UnderwritingCase):
    def test_slip_offset_restores_real_minute_and_derives_station_state(self):
        self.register_catalog()
        quote = self.quote()
        self.assertEqual(quote["arrangement_count"], 2)
        self.assertEqual(quote["park_order"], ["P0", "P1"])
        self.assertEqual(quote["arrangements"], [["R0", "R1"], ["R1", "R0"]])
        outcome = quote["voucher_outcomes"][0]
        self.assertEqual(outcome["term"], "voucher-good")
        self.assertEqual((outcome["minimum"], outcome["maximum"]), (8, 8))
        self.assertEqual(outcome["minimum_matchings"], [["R0", "R1"], ["R1", "R0"]])

    def test_expired_observation_pays_the_partial_voucher_rule(self):
        # Distinct payouts break the symmetric totals: the swap ends with one fully qualified
        # night (5) and one fully expired night, while identity leaves one point expired each night.
        rules = [
            {"when": ["both_qualified", "appointment_open"], "payout": 5},
            {"when": ["exactly_one_expired"], "payout": 2},
            {"when": [], "payout": 0},
        ]
        self.call("register-weather-term", {"term": "voucher-split", "kind": "voucher", "rules": rules})
        self.call("register-weather-term", {"term": "policy-split", "kind": "policy", "rules": rules})
        self.call("register-underwriting-policy",
                  {"policy": "p1", "term": "policy-split", "premium": 1})
        self.call("open-underwriting-desk", {"desk": "d1", "cash": 10})
        data = self.batch(
            voucher_terms=["voucher-split"],
            park_slips=[
                {"id": "P0", "offset": 1, "partners": ["R0", "R1"]},
                {"id": "P1", "offset": 0, "partners": ["R0", "R1"]},
            ],
            ridge_slips=[
                {"id": "R0", "offset": 0, "partners": ["P0", "P1"]},
                {"id": "R1", "offset": 1, "partners": ["P0", "P1"]},
            ],
            nights=[
                {"night": "n1", "park_observation": OBS96,
                 "ridge_observation": {"observed_at": 96, "cloud_percent": 48, "visibility_km10": 42}},
                {"night": "n2", "park_observation": OBS96,
                 "ridge_observation": {"observed_at": 96, "cloud_percent": 48, "visibility_km10": 42}},
            ],
        )
        quote = self.call("price-weather-cover", data)
        outcome = quote["voucher_outcomes"][0]
        self.assertEqual(outcome["minimum"], 4)
        self.assertEqual(outcome["maximum"], 5)
        self.assertEqual(outcome["minimum_matchings"], [["R0", "R1"]])
        self.assertEqual(outcome["maximum_matchings"], [["R1", "R0"]])

    def test_edges_require_mutual_listing_before_they_match(self):
        self.register_catalog()
        data = self.batch(ridge_slips=[
            {"id": "R0", "offset": 0, "partners": ["P0", "P1"]},
            {"id": "R1", "offset": 1, "partners": ["P0"]},  # never lists P1
        ])
        quote = self.call("price-weather-cover", data)
        # P1 may only take R0, which forces P0->R1: a single arrangement survives.
        self.assertEqual(quote["arrangements"], [["R1", "R0"]])

    def test_recovered_pairing_prunes_the_arrangement_space(self):
        self.register_catalog()
        quote = self.quote(pairings=[{"park": "P0", "ridge": "R1"}])
        self.assertEqual(quote["arrangements"], [["R1", "R0"]])

    def test_term_validation_requires_a_fallback_rule(self):
        with self.assertRaises(ValueError):
            underwriting.validate_rules([{"when": ["both_qualified"], "payout": 4}])
        with self.assertRaises(ValueError):
            underwriting.validate_rules([{"when": ["nonsense"], "payout": 1}, {"when": [], "payout": 0}])

    def test_first_matching_rule_wins_and_otherwise_matches_any_night(self):
        rules = [
            {"when": ["both_qualified"], "payout": 9},
            {"when": ["otherwise"], "payout": 1},
        ]
        view = {"qualified_count": 2, "expired_count": 0, "unfit_count": 0, "appointment_open": False}
        self.assertEqual(underwriting.term_payout(rules, view), 9)
        view = {"qualified_count": 1, "expired_count": 1, "unfit_count": 0, "appointment_open": False}
        self.assertEqual(underwriting.term_payout(rules, view), 1)


class QuoteAndSignTests(UnderwritingCase):
    def test_pareto_frontier_keeps_only_nondominated_premium_reserve_plans(self):
        self.register_catalog()
        tiers = self.quote()["tiers"]
        self.assertEqual([(tier["premium"], tier["reserve"], tier["policies"]) for tier in tiers],
                         [(0, 8, []), (1, 0, ["p1"])])

    def test_repeated_quote_is_cached_under_100_ms_and_leaves_state_untouched(self):
        self.register_catalog()
        self.quote()
        start = time.perf_counter()
        for _ in range(20):
            quote = self.quote()
        elapsed = time.perf_counter() - start
        self.assertTrue(quote["replayed"])
        self.assertLess(elapsed, 2.0)
        self.assertLess((time.perf_counter() - start) / 20, 0.1)
        desk = self.call("show-underwriting-desk", {"desk": "d1"})
        self.assertEqual(desk, {"desk": "d1", "cash": 10, "escrowed_tokens": 0,
                                "premium_spent": 0, "order_count": 0})

    def test_conflicting_quote_payload_reuses_batch_id_as_conflict(self):
        self.register_catalog()
        self.quote()
        self.expect_error("price-weather-cover", self.batch(batch="b1", runbook=RUNBOOK | {"query_at": 117}),
                          409, "batch_conflict")

    def test_sign_without_policy_escrows_full_worst_case_reserve(self):
        self.register_catalog()
        self.quote()
        order = self.call("sign-underwriting-order",
                          {"order": "o1", "batch": "b1", "max_premium": 0, "max_reserve": 8,
                           "preference": "premium"})
        self.assertEqual(order["policies"], [])
        self.assertEqual((order["premium"], order["signed_reserve"], order["current_reserve"]), (0, 8, 8))
        self.assertTrue(order["within_budget"])
        desk = self.call("show-underwriting-desk", {"desk": "d1"})
        self.assertEqual(desk["cash"], 2)
        self.assertEqual(desk["escrowed_tokens"], 8)

    def test_sign_with_policy_pays_premium_and_needs_no_reserve(self):
        self.register_catalog()
        self.quote()
        order = self.call("sign-underwriting-order",
                          {"order": "o1", "batch": "b1", "max_premium": 1, "max_reserve": 0,
                           "preference": "premium"})
        self.assertEqual(order["policies"], ["p1"])
        self.assertEqual((order["premium"], order["current_reserve"]), (1, 0))
        self.assertEqual(order["signed_pairings"], [])
        desk = self.call("show-underwriting-desk", {"desk": "d1"})
        self.assertEqual(desk["cash"], 9)
        self.assertEqual(desk["premium_spent"], 1)
        with self.app.storage.connection() as db:
            row = dict(db.execute(
                "SELECT available,sold_order FROM uw_policies WHERE id='p1'").fetchone())
            self.assertEqual(row, {"available": 0, "sold_order": "o1"})

    def test_budget_that_fits_nothing_falls_back_to_preferred_axis_and_flags_it(self):
        self.register_catalog()
        self.quote()
        # Neither (0,0) exists; premium preference spends nothing and accepts the 8-token reserve.
        order = self.call("sign-underwriting-order",
                          {"order": "o1", "batch": "b1", "max_premium": 0, "max_reserve": 0,
                           "preference": "premium"})
        self.assertFalse(order["within_budget"])
        self.assertEqual((order["premium"], order["current_reserve"]), (0, 8))
        # Reserve preference instead buys the policy and pays premium 1.
        second = self.call("sign-underwriting-order",
                           {"order": "o2", "batch": "b1", "max_premium": 0, "max_reserve": 0,
                            "preference": "reserve"})
        self.assertFalse(second["within_budget"])
        self.assertEqual((second["premium"], second["current_reserve"]), (1, 0))

    def test_insufficient_float_blocks_the_order_and_leaves_policy_available(self):
        self.call("register-weather-term",
                  {"term": "voucher-good", "kind": "voucher", "rules": VOUCHER_RULES})
        self.call("register-weather-term",
                  {"term": "policy-good", "kind": "policy", "rules": VOUCHER_RULES})
        self.call("register-underwriting-policy",
                  {"policy": "p1", "term": "policy-good", "premium": 1})
        self.call("open-underwriting-desk", {"desk": "d1", "cash": 3})
        self.quote()
        self.expect_error("sign-underwriting-order",
                          {"order": "o1", "batch": "b1", "max_premium": 0, "max_reserve": 20,
                           "preference": "premium"}, 409, "cash_insufficient")
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT available FROM uw_policies WHERE id='p1'").fetchone()[0], 1)

    def test_sign_retry_with_same_request_does_not_charge_twice(self):
        self.register_catalog()
        self.quote()
        payload = {"order": "o1", "batch": "b1", "max_premium": 1, "max_reserve": 0,
                   "preference": "premium"}
        first, replayed_first = self.app.dispatch("sign-underwriting-order", payload)
        again, replayed_again = self.app.dispatch("sign-underwriting-order", payload)
        self.assertFalse(replayed_first)
        self.assertFalse(replayed_again)  # no transport key: the outer replay flag stays false
        # The natural key makes the second call replay the stored receipt without another charge.
        self.assertFalse(first["replayed"])
        self.assertTrue(again["replayed"])
        self.assertEqual({key: value for key, value in first.items() if key != "replayed"},
                         {key: value for key, value in again.items() if key != "replayed"})
        desk = self.call("show-underwriting-desk", {"desk": "d1"})
        self.assertEqual(desk["cash"], 9)

    def test_idempotency_key_makes_transport_retry_play_back_the_receipt(self):
        self.register_catalog()
        self.quote()
        payload = {"order": "o1", "batch": "b1", "max_premium": 1, "max_reserve": 0,
                   "preference": "premium"}
        first, replayed_first = self.app.dispatch("sign-underwriting-order", payload, "desk-key-1")
        again, replayed_again = self.app.dispatch("sign-underwriting-order", payload, "desk-key-1")
        self.assertFalse(replayed_first)
        self.assertTrue(replayed_again)
        # Transport replay returns the exact stored response, including the original replay flag.
        self.assertEqual(first, again)
        self.assertEqual(self.call("show-underwriting-desk", {"desk": "d1"})["cash"], 9)

    def test_same_order_id_with_different_request_is_a_conflict(self):
        self.register_catalog()
        self.quote()
        self.call("sign-underwriting-order",
                  {"order": "o1", "batch": "b1", "max_premium": 1, "max_reserve": 0,
                   "preference": "premium"})
        self.expect_error("sign-underwriting-order",
                          {"order": "o1", "batch": "b1", "max_premium": 0, "max_reserve": 8,
                           "preference": "reserve"}, 409, "order_conflict")

    def test_parallel_signing_sells_a_policy_exactly_once(self):
        # Float covers every order's no-policy fallback so the only serialization is the policy row.
        self.call("register-weather-term",
                  {"term": "voucher-good", "kind": "voucher", "rules": VOUCHER_RULES})
        self.call("register-weather-term",
                  {"term": "policy-good", "kind": "policy", "rules": VOUCHER_RULES})
        self.call("register-underwriting-policy",
                  {"policy": "p1", "term": "policy-good", "premium": 1})
        self.call("open-underwriting-desk", {"desk": "d1", "cash": 40})
        self.quote()

        def sign(suffix):
            return self.app.dispatch("sign-underwriting-order",
                                     {"order": "o" + suffix, "batch": "b1", "max_premium": 1,
                                      "max_reserve": 0, "preference": "premium"})

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(sign, ["1", "2", "3", "4"]))
        bodies = [body for body, _ in results]
        winners = [body for body in bodies if body["policies"] == ["p1"]]
        losers = [body for body in bodies if not body["policies"]]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(losers), 3)
        self.assertEqual({body["premium"] for body in losers}, {0})
        self.assertEqual({body["current_reserve"] for body in losers}, {8})
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM uw_order_policies").fetchone()[0], 1)
            self.assertEqual(db.execute(
                "SELECT count(*) FROM uw_policies WHERE available=0").fetchone()[0], 1)
        desk = self.call("show-underwriting-desk", {"desk": "d1"})
        self.assertEqual(desk["premium_spent"], 1)
        self.assertEqual(desk["escrowed_tokens"], 24)

    def test_policy_term_kind_is_checked(self):
        self.call("register-weather-term",
                  {"term": "voucher-good", "kind": "voucher", "rules": VOUCHER_RULES})
        self.expect_error("register-underwriting-policy",
                          {"policy": "p1", "term": "voucher-good", "premium": 1},
                          422, "term_kind_conflict")

    def test_unknown_term_and_batch_are_structural_404s(self):
        self.register_catalog()
        self.expect_error("price-weather-cover",
                          self.batch(voucher_terms=["missing-term"]), 404, "term_unknown")
        self.quote()
        self.expect_error("read-underwriting-order", {"order": "missing"}, 404, "order_unknown")
        self.expect_error("receive-pairing-stub",
                          {"batch": "missing", "park": "P0", "ridge": "R0", "source": "s"},
                          404, "batch_unknown")


SPLIT_RULES = [
    {"when": ["both_qualified", "appointment_open"], "payout": 5},
    {"when": ["exactly_one_expired"], "payout": 2},
    {"when": [], "payout": 0},
]
RIDGE96 = {"observed_at": 96, "cloud_percent": 48, "visibility_km10": 42}
SPLIT_OVERRIDES = dict(
    park_slips=[
        {"id": "P0", "offset": 1, "partners": ["R0", "R1"]},
        {"id": "P1", "offset": 0, "partners": ["R0", "R1"]},
    ],
    ridge_slips=[
        {"id": "R0", "offset": 0, "partners": ["P0", "P1"]},
        {"id": "R1", "offset": 1, "partners": ["P0", "P1"]},
    ],
    nights=[
        {"night": "n1", "park_observation": OBS96, "ridge_observation": RIDGE96},
        {"night": "n2", "park_observation": OBS96, "ridge_observation": RIDGE96},
    ],
)


class PairingStubTests(UnderwritingCase):
    def _open_split_desk(self):
        self.call("register-weather-term",
                  {"term": "voucher-split", "kind": "voucher", "rules": SPLIT_RULES})
        self.call("register-weather-term",
                  {"term": "policy-split", "kind": "policy", "rules": SPLIT_RULES})
        self.call("register-underwriting-policy",
                  {"policy": "p1", "term": "policy-split", "premium": 1})
        self.call("open-underwriting-desk", {"desk": "d1", "cash": 10})

    def _signed_uninsured(self):
        self._open_split_desk()
        self.quote(voucher_terms=["voucher-split"], **SPLIT_OVERRIDES)
        self.call("sign-underwriting-order",
                  {"order": "o1", "batch": "b1", "max_premium": 0, "max_reserve": 8,
                   "preference": "premium"})

    def test_late_stub_revalues_the_reserve_and_returns_released_tokens(self):
        # Worst case over both arrangements is 5; the identity pairing only needs 4, so fixing
        # P0->R0 releases one token back to the desk float.
        self._signed_uninsured()
        result = self.call("receive-pairing-stub",
                           {"batch": "b1", "park": "P0", "ridge": "R0", "source": "stub-1"})
        self.assertTrue(result["added"])
        self.assertEqual(result["remaining_arrangements"], 1)
        self.assertEqual(result["pairings"], [{"park": "P0", "ridge": "R0"}])
        self.assertEqual(result["orders"],
                         [{"order": "o1", "reserve_before": 5, "reserve_now": 4, "refunded": 1}])
        self.assertEqual(result["desk_cash"], 6)  # 10 - 5 escrowed + 1 released
        readback = self.call("read-underwriting-order", {"order": "o1"})
        self.assertEqual(readback["current_reserve"], 4)
        self.assertEqual(readback["reserve_released"], 1)
        self.assertEqual(readback["signed_reserve"], 5)
        self.assertEqual(readback["policies"], [])
        self.assertEqual(readback["current_pairings"],
                         [{"park": "P0", "ridge": "R0", "source": "stub-1"}])

    def test_duplicate_stub_is_idempotent_and_keeps_the_float(self):
        self._signed_uninsured()
        payload = {"batch": "b1", "park": "P0", "ridge": "R0", "source": "stub-1"}
        first = self.call("receive-pairing-stub", payload)
        again = self.call("receive-pairing-stub", payload)
        self.assertTrue(first["added"])
        self.assertFalse(again["added"])
        self.assertEqual(first["desk_cash"], again["desk_cash"])

    def test_contradictory_stub_is_rejected_without_touching_balances(self):
        self._signed_uninsured()
        self.call("receive-pairing-stub",
                  {"batch": "b1", "park": "P0", "ridge": "R0", "source": "stub-1"})
        self.expect_error("receive-pairing-stub",
                          {"batch": "b1", "park": "P0", "ridge": "R1", "source": "stub-2"},
                          422, "pairing_conflict")
        desk = self.call("show-underwriting-desk", {"desk": "d1"})
        self.assertEqual(desk["escrowed_tokens"], 4)
        self.assertEqual(desk["cash"], 6)

    def test_stub_outside_the_listed_edges_makes_the_batch_unmatchable(self):
        self._open_split_desk()
        overrides = dict(SPLIT_OVERRIDES, ridge_slips=[
            {"id": "R0", "offset": 0, "partners": ["P0", "P1"]},
            {"id": "R1", "offset": 1, "partners": ["P0"]},
        ])
        self.call("price-weather-cover", self.batch(voucher_terms=["voucher-split"], **overrides))
        self.expect_error("receive-pairing-stub",
                          {"batch": "b1", "park": "P1", "ridge": "R1", "source": "stub-x"},
                          422, "invalid_action_input")
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM uw_batch_pairings").fetchone()[0], 0)

    def test_insured_order_still_revalues_against_new_stubs(self):
        self._open_split_desk()
        self.quote(voucher_terms=["voucher-split"], **SPLIT_OVERRIDES)
        self.call("sign-underwriting-order",
                  {"order": "o1", "batch": "b1", "max_premium": 1, "max_reserve": 0,
                   "preference": "premium"})
        result = self.call("receive-pairing-stub",
                           {"batch": "b1", "park": "P0", "ridge": "R0", "source": "stub-1"})
        self.assertEqual(result["orders"][0]["reserve_now"], 0)
        readback = self.call("read-underwriting-order", {"order": "o1"})
        self.assertEqual(readback["policies"], ["p1"])
        self.assertEqual(readback["premium"], 1)


class CatalogTests(UnderwritingCase):
    def test_term_and_policy_replay_keep_identifiers_stable(self):
        term = {"term": "voucher-good", "kind": "voucher", "rules": VOUCHER_RULES}
        first = self.call("register-weather-term", term)
        again = self.call("register-weather-term", term)
        self.assertFalse(first["replayed"])
        self.assertTrue(again["replayed"])
        changed = term | {"rules": [{"when": ["both_qualified"], "payout": 5}, {"when": [], "payout": 0}]}
        self.expect_error("register-weather-term", changed, 409, "term_conflict")

    def test_desk_replay_and_conflict(self):
        self.call("open-underwriting-desk", {"desk": "d1", "cash": 5})
        self.assertTrue(self.call("open-underwriting-desk", {"desk": "d1", "cash": 5})["replayed"])
        self.expect_error("open-underwriting-desk", {"desk": "d1", "cash": 6}, 409, "desk_conflict")

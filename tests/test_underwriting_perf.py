"""Performance and size bounds for weather cover quotes."""
import time
import unittest

from service.domain import underwriting
from tests.test_underwriting import UnderwritingCase, VOUCHER_RULES, RUNBOOK, OBS96, OBS104


class QuotePerformanceTests(UnderwritingCase):
    def _catalog(self, policy_count):
        self.call("register-weather-term",
                  {"term": "voucher-good", "kind": "voucher", "rules": VOUCHER_RULES})
        self.call("register-weather-term",
                  {"term": "policy-good", "kind": "policy", "rules": VOUCHER_RULES})
        for index in range(policy_count):
            self.call("register-underwriting-policy",
                      {"policy": f"p{index}", "term": "policy-good", "premium": (index % 3) + 1})
        self.call("open-underwriting-desk", {"desk": "d1", "cash": 1_000_000})

    def _full_mesh(self, size):
        park = [{"id": f"P{i}", "offset": i % 3,
                 "partners": [f"R{j}" for j in range(size)]} for i in range(size)]
        ridge = [{"id": f"R{i}", "offset": i % 2,
                  "partners": [f"P{j}" for j in range(size)]} for i in range(size)]
        nights = [
            {"night": f"night{i}",
             "park_observation": OBS96,
             "ridge_observation": {"observed_at": 104 - i, "cloud_percent": 48, "visibility_km10": 42}}
            for i in range(size)
        ]
        return park, ridge, nights

    def test_twenty_cached_quotes_each_finish_under_100ms(self):
        self._catalog(underwriting.MAX_QUOTE_POLICIES)
        size = underwriting.MAX_SLIPS
        park, ridge, nights = self._full_mesh(size)
        data = self.batch(park_slips=park, ridge_slips=ridge, nights=nights)
        first = self.call("price-weather-cover", data)
        self.assertEqual(first["arrangement_count"], 24)
        durations = []
        for _ in range(20):
            start = time.perf_counter()
            quote = self.call("price-weather-cover", data)
            durations.append((time.perf_counter() - start) * 1000)
            self.assertTrue(quote["replayed"])
        self.assertLess(max(durations), 100)

    def test_fresh_quote_at_the_admitted_caps_stays_under_the_counter_budget(self):
        self._catalog(underwriting.MAX_QUOTE_POLICIES)
        park, ridge, nights = self._full_mesh(underwriting.MAX_SLIPS)
        start = time.perf_counter()
        quote = self.call("price-weather-cover",
                          self.batch(batch="fresh", park_slips=park, ridge_slips=ridge, nights=nights))
        elapsed = (time.perf_counter() - start) * 1000
        self.assertLess(elapsed, 100)
        self.assertEqual(quote["arrangement_count"], 24)

    def test_more_than_four_slips_per_station_is_rejected(self):
        self._catalog(2)
        park, ridge, nights = self._full_mesh(underwriting.MAX_SLIPS + 1)
        self.expect_error("price-weather-cover",
                          self.batch(park_slips=park, ridge_slips=ridge, nights=nights),
                          422, "invalid_action_input")

    def test_more_than_eight_available_policies_is_rejected(self):
        self._catalog(underwriting.MAX_QUOTE_POLICIES + 1)
        self.expect_error("price-weather-cover", self.batch(), 422, "invalid_action_input")

    def test_arrangement_count_guard_rejects_unbounded_matchings(self):
        parsed = underwriting.parse_request(self.batch())
        # Simulate an oversized matching set directly against the pure builder.
        terms = {term: VOUCHER_RULES for term in parsed["voucher_terms"]}
        matchings = [tuple(f"R{i}") for i in range(underwriting.MAX_ARRANGEMENTS + 1)]
        original = underwriting.enumerate_matchings
        underwriting.enumerate_matchings = lambda parsed, fixed=None: matchings  # type: ignore
        try:
            with self.assertRaises(ValueError):
                underwriting.build_quote(parsed, terms, {}, [])
        finally:
            underwriting.enumerate_matchings = original  # type: ignore

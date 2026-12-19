import unittest
from unittest.mock import patch

from engine.models import FundingPoint
from engine.providers.binance_rest import fetch_funding_history
from engine.strategy.execution_realism import FundingLeg, settle_bar_funding


HOUR = 3_600_000
BOUNDARY = 8 * HOUR
CLOSE = BOUNDARY - 1
PREVIOUS = 4 * HOUR - 1


class TestPR2CFunding(unittest.TestCase):
    def test_funding_parser_preserves_optional_venue_mark_and_timestamp(self):
        response = [
            {"fundingTime": BOUNDARY + 15, "fundingRate": "0.001", "markPrice": "250"},
            {"fundingTime": BOUNDARY + HOUR, "fundingRate": "-0.002"},
        ]
        with patch("engine.providers.binance_rest._http_get_json", return_value=response):
            points = fetch_funding_history("BTCUSDT", days=1, end_time_ms=12 * HOUR)
        self.assertEqual(points, [FundingPoint(BOUNDARY + 15, .001, 250),
                                  FundingPoint(BOUNDARY + HOUR, -.002)])
        self.assertIsNone(FundingPoint(**{"funding_time_ms": 1, "funding_rate": .01}).mark_price)

    def test_funding_parser_rejects_conflicting_marks_for_one_timestamp(self):
        response = [
            {"fundingTime": BOUNDARY, "fundingRate": "0.001", "markPrice": "250"},
            {"fundingTime": BOUNDARY, "fundingRate": "0.001", "markPrice": "251"},
        ]
        with patch("engine.providers.binance_rest._http_get_json", return_value=response):
            with self.assertRaisesRegex(ValueError, "Conflicting funding"):
                fetch_funding_history("BTCUSDT", days=1, end_time_ms=12 * HOUR)

    def test_exit_owns_nominal_boundary_and_positive_jitter_open_does_not(self):
        for jitter in (0, 15, 15_000):
            with self.subTest(jitter=jitter):
                point = FundingPoint(BOUNDARY + jitter, .01, 100)
                exit_row, = settle_bar_funding([point], [FundingLeg(1, 2, BOUNDARY)], "LONG",
                                               PREVIOUS, CLOSE)
                entry_row, = settle_bar_funding([point], [FundingLeg(BOUNDARY, 2)], "LONG",
                                                PREVIOUS, CLOSE)
                self.assertEqual(exit_row.funding_time_ms, BOUNDARY + jitter)
                self.assertEqual(exit_row.effective_bound_ms, BOUNDARY)
                self.assertEqual(exit_row.cash_flow, -2)
                self.assertIn("AMBIGUOUS_FUNDING_TIMING", exit_row.flags)
                self.assertEqual(entry_row.cash_flow, 0)
                if jitter:
                    self.assertEqual(exit_row.alternate_cash_flows, (0,))
                    self.assertEqual(entry_row.alternate_cash_flows, (-2,))
                self.assertEqual(settle_bar_funding([point], [FundingLeg(1, 2)], "LONG",
                                                    CLOSE, CLOSE + 4 * HOUR), ())

    def test_points_beyond_deviation_are_owned_by_next_bar(self):
        point = FundingPoint(BOUNDARY + 15_001, .01, 100)
        self.assertEqual(settle_bar_funding([point], [FundingLeg(1, 1)], "LONG", PREVIOUS, CLOSE), ())
        row, = settle_bar_funding([point], [FundingLeg(BOUNDARY, 1)], "LONG", CLOSE, CLOSE + 4 * HOUR)
        self.assertEqual(row.effective_bound_ms, BOUNDARY + 15_001)
        self.assertEqual(row.cash_flow, -1)

    def test_actual_timestamp_is_used_when_finer_position_evidence_is_available(self):
        event = FundingPoint(BOUNDARY + 15, .01, 100)
        row, = settle_bar_funding([event], [FundingLeg(BOUNDARY, 1)], "SHORT",
                                  PREVIOUS, CLOSE, use_bar_bounds=False)
        self.assertEqual(row.effective_bound_ms, BOUNDARY + 15)
        self.assertEqual(row.cash_flow, 1)

    def test_historical_mark_proxy_and_per_leg_causal_alternatives(self):
        point = FundingPoint(7 * HOUR, .01)
        legs = [FundingLeg(1, 1, BOUNDARY, alternate_exit_ms=4 * HOUR),
                FundingLeg(BOUNDARY, 2, alternate_entry_ms=4 * HOUR)]
        row, = settle_bar_funding([point], legs, "SHORT", PREVIOUS, CLOSE, historical_perp_close=200)
        self.assertEqual((row.quantity, row.cash_flow, row.mark_source), (1, 2, "PROXY_PERP_CLOSE"))
        self.assertIn("AMBIGUOUS_FUNDING_TIMING", row.flags)
        self.assertEqual(row.alternate_cash_flows, (0, 4, 6))
        unknown, = settle_bar_funding([point], legs, "LONG", PREVIOUS, CLOSE)
        self.assertIsNone(unknown.cash_flow)
        self.assertIn("MISSING_FUNDING_MARK", unknown.flags)

    def test_duplicate_retry_and_variable_cadence_are_timestamp_driven(self):
        points = [FundingPoint(h * HOUR, -.01, 100) for h in (4, 8, 9, 10)]
        earliest = -1
        latest = 12 * HOUR - 1
        leg = FundingLeg(1, 2)
        rows = settle_bar_funding(points + [points[-1]], [leg], "LONG", earliest, latest,
                                  applied_funding_times={8 * HOUR})
        self.assertEqual([row.funding_time_ms for row in rows], [h * HOUR for h in (4, 9, 10)])
        self.assertEqual([row.cash_flow for row in rows], [2, 2, 2])
        with self.assertRaisesRegex(ValueError, "Conflicting funding"):
            settle_bar_funding(points + [FundingPoint(10 * HOUR, -.01, 101)],
                               [leg], "LONG", earliest, latest)
        exact, = settle_bar_funding([FundingPoint(7 * HOUR, .01, 100)],
                                    [FundingLeg(1, 2, 6 * HOUR)], "LONG", PREVIOUS, CLOSE)
        self.assertEqual(exact.cash_flow, 0)

"""Offline fixtures. Never instantiate a broker or send an order."""
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import TestCase

from src.strategy_spec_service.copilot_conditional_state import (
    BAR, FinalBar, QuoteEvidence, expire, from_iso, price_boundary, session_window,
    step, terminal, validate_entry,
)


def stamp(text):
    return from_iso(f"2026-11-23T{text}:00-05:00")


def fixture(side="buy"):
    long = side == "buy"
    start, end = session_window(stamp("09:31"))
    return {
        "status": "waiting_breakout", "revision": 1, "barsWaited": 0, "brokerSubmitted": False,
        "armedAt": stamp("09:31").timestamp(), "expiresAt": stamp("10:15").timestamp(),
        "firstEligibleBarStart": stamp("09:35").isoformat(),
        "conditionalPlan": {
            "symbol": "MNQ", "contract": {"id": 42, "localSymbol": "MNQZ6"}, "side": side,
            "sourceSubscriptionId": "MNQ|bar_5m",
            "breakoutPrice": "25886.75" if long else "25825.00",
            "stopLossPrice": "25859.75" if long else "25886.75",
            "takeProfitPrice": "25953.25" if long else "25687.25", "tickSize": "0.25",
            "session": {"startsAt": start.isoformat(), "endsAt": end.isoformat()},
        },
    }


def bar(end, low, high, close, **overrides):
    end = stamp(end)
    return FinalBar.from_confirmed_event({
        "schemaVersion": "market.confirmed-close.v1", "isClosed": True, "timeframe": "5m",
        "symbol": "MNQ", "contractId": 42, "localSymbol": "MNQZ6", "subscriptionId": "MNQ|bar_5m",
        "start": (end - BAR).isoformat(), "end": end.isoformat(),
        "low": low, "high": high, "close": close, **overrides,
    })


def observe(receipt, event):
    return step(receipt, event, event.end + timedelta(seconds=1))


class ConditionalStateTests(TestCase):
    def test_mirror_breakouts_require_two_distinct_final_bars_and_never_submit(self):
        for side, breakout, retest in [
            ("buy", bar("09:40", 25885, 25900, 25893), bar("09:45", 25886.75, 25897, 25889)),
            ("sell", bar("09:40", 25818, 25827, 25820), bar("09:45", 25818, 25825, 25821)),
        ]:
            first = observe(fixture(side), breakout)
            self.assertEqual((first["status"], first["barsWaited"]), ("waiting_retest", 0))
            self.assertIs(observe(first, breakout), first)
            second = observe(first, retest)
            self.assertTrue(second["setupConfirmed"])
            self.assertFalse(second["brokerSubmitted"])
            self.assertEqual(second["reason"], "COPILOT_CONDITIONAL_QUOTE_UNAVAILABLE")
            self.assertIs(observe(second, retest), second)

    def test_open_wrong_interval_prior_stale_or_wrong_contract_bar_is_ignored(self):
        for override in ({"timeframe": "1m"}, {"isClosed": False}, {"schemaVersion": "market.snapshot.v1"}):
            with self.assertRaises(ValueError):
                bar("09:40", 25885, 25900, 25893, **override)
        current = fixture()
        for event in (
            bar("09:35", 25885, 25900, 25893),
            bar("09:40", 25885, 25900, 25893, contractId=91),
            bar("09:40", 25885, 25900, 25893, localSymbol="MNQH7"),
            bar("09:40", 25885, 25900, 25893, symbol="NQ"),
        ):
            self.assertIs(observe(current, event), current)
        recent = bar("09:40", 25885, 25900, 25893)
        self.assertIs(step(current, recent, stamp("09:42")), current)
        self.assertIs(step(current, recent, stamp("09:39")), current)
        intrabar_cross = bar("09:40", 25885, 25900, 25886.75)
        self.assertEqual(observe(current, intrabar_cross)["status"], "waiting_breakout")

    def test_expiry_failed_retest_stale_gap_and_bracket_touch_are_terminal(self):
        current = observe(fixture(), bar("09:40", 25885, 25900, 25893))
        for label, event, reason in (
            ("failed", bar("09:45", 25885, 25902, 25886.75), "RETEST_FAILED"),
            ("gap", bar("09:50", 25885, 25902, 25893), "BAR_GAP"),
            ("preexisting exit", bar("09:45", 25856, 25902, 25893), "EXIT_LEVEL_ALREADY_TOUCHED"),
        ):
            with self.subTest(label):
                failed = observe(current, event)
                self.assertEqual(failed["reason"], "COPILOT_CONDITIONAL_" + reason)
                self.assertFalse(failed["brokerSubmitted"])
        for i, time in enumerate(("09:45", "09:50", "09:55"), 1):
            current = observe(current, bar(time, 25890, 25900, 25893))
            self.assertEqual(current["barsWaited"], i)
        self.assertEqual(current["status"], "expired")
        self.assertEqual(expire(fixture(), stamp("10:15"))["status"], "expired")
        cancelled = terminal(fixture(), "cancelled", "COPILOT_CONDITIONAL_CANCELLED")
        self.assertIs(observe(cancelled, bar("09:40", 25885, 25900, 25893)), cancelled)

    def test_missing_first_eligible_or_later_prebreakout_close_fails_closed(self):
        passed_over_first = bar("09:45", 25885, 25900, 25893)
        missed = observe(fixture(), passed_over_first)
        self.assertEqual((missed["status"], missed["reason"]),
                         ("invalidated", "COPILOT_CONDITIONAL_BAR_GAP"))
        ordinary_first = bar("09:40", 25880, 25888, 25884)
        waiting = observe(fixture(), ordinary_first)
        self.assertEqual(waiting["status"], "waiting_breakout")
        missed = observe(waiting, bar("09:50", 25882, 25900, 25893))
        self.assertEqual(missed["reason"], "COPILOT_CONDITIONAL_BAR_GAP")

    def test_wrong_session_slot_never_triggers(self):
        for time in ("09:30", "12:00"):
            current = fixture()
            current["expiresAt"] = stamp("13:00").timestamp()
            self.assertIs(observe(current, bar(time, 25885, 25900, 25893)), current)

    def test_gross_bounds_exact_and_net_checks_separate_risk_and_price(self):
        tick = Decimal(".25")
        self.assertEqual(price_boundary("buy", "25859.75", "25953.25", 0, tick), Decimal("25890.75"))
        self.assertEqual(price_boundary("sell", "25886.75", "25687.25", 0, tick), Decimal("25820.25"))
        now = stamp("09:45")
        buy, sell = fixture()["conditionalPlan"], fixture("sell")["conditionalPlan"]
        o = QuoteEvidence(42, now, Decimal("25888.75"), Decimal("25889"), Decimal("1"))
        self.assertEqual(validate_entry(buy, o, True, now), (None, Decimal("25889.75")))
        self.assertEqual(validate_entry(buy, o, False, now)[0], "COPILOT_CONDITIONAL_RISK_UNAVAILABLE_OR_DENIED")
        self.assertEqual(validate_entry(buy, o, True, now + timedelta(seconds=6))[0], "COPILOT_CONDITIONAL_QUOTE_STALE")
        out = QuoteEvidence(42, now, Decimal("25890"), Decimal("25890.25"), Decimal("1"))
        self.assertEqual(validate_entry(buy, out, True, now)[0], "COPILOT_CONDITIONAL_PRICE_OUTSIDE_BOUNDARY")
        too_low = QuoteEvidence(42, now, Decimal("25820.5"), Decimal("25820.75"), Decimal("1"))
        self.assertEqual(validate_entry(sell, too_low, True, now)[0], "COPILOT_CONDITIONAL_PRICE_OUTSIDE_BOUNDARY")

from unittest import TestCase
from unittest.mock import Mock
from .bridge609 import AccountClock, instructions
from .stream609 import KEY


class TestBridge(TestCase):
    def setUp(self):
        self.clock = AccountClock(None, None, None, 0)
        self.stream = Mock(last=100)
        self.stream.decide.return_value = {}
        self.state = dict(positions={}, pending_orders={}, pending_reductions={})

    def test_callback_once(self):
        event = {"action": "close"}
        snap = (self.state, [(8, 99, event)], {})
        self.assertEqual(self.clock.advance(self.stream, 100, snap), ())
        self.stream.decide.assert_called_once_with(100, self.state, [event])
        with self.assertRaises(ValueError):
            self.clock.advance(self.stream, 110, snap)
        with self.assertRaises(ValueError):
            self.clock.advance(self.stream, 120, (self.state, [], {}))
        self.stream.decide.assert_called_once()

    def test_separate_clocks(self):
        for fills in [[(1, 100, {}), (2, 101, {})], [(1, 201, {})]]:
            with self.assertRaises(ValueError):
                AccountClock(None, None, None, 0).advance(self.stream, 200, (self.state, fills, {}))
        self.stream.decide.assert_not_called()

    def test_no_countertrade_or_overwrite(self):
        for name in self.state:
            for side in ("LONG", "SHORT"):
                state = dict(self.state, **{name: {KEY: {side: {"size": 1}}}})
                if name == "positions" and side == "LONG":
                    continue
                with self.assertRaises(ValueError):
                    instructions(self.stream, state, {KEY: {"LONG": {"target_quantity": 1}}})
        self.stream.instruction.assert_not_called()

    def test_native_single_and_split(self):
        for side, order, method in [
            ("LONG", {"target_quantity": 1}, self.stream.instruction),
            ("SHORT", {"primary": {}}, self.stream.split_exit),
        ]:
            instructions(self.stream, self.state, {KEY: {side: order}})
            method.assert_called_once()

    def test_idle_spot_journal_invalidates_on_any_change(self):
        from unittest.mock import patch

        c = self.clock
        c.spot = Mock()
        c.spot.db.total_changes = 0
        empty = dict(working=False, free_base=0, free_cash=20)
        with (
            patch(__package__ + ".bridge609.spot_state", return_value=empty) as spot,
            patch(__package__ + ".bridge609.account_state", return_value=({}, [])) as futures,
            patch(__package__ + ".bridge609.millis", side_effect=[0, 5000, 60000, 61000, 62000]),
        ):
            for t in range(3):
                c.snapshot(10, 0)
            self.assertEqual(spot.call_count, 2)
            c.spot.db.total_changes += 1
            spot.return_value = dict(empty, working=True)
            c.snapshot(10, 0)
            c.snapshot(10, 0)
            self.assertEqual(spot.call_count, 4)
            self.assertEqual(futures.call_count, 5)

    def test_long_flat_only_cache_and_explicit_force(self):
        from unittest.mock import patch

        c = self.clock
        c.spot = Mock()
        c.spot.db.total_changes = 0
        empty = {"working": False, "free_base": 0, "free_cash": 20}
        with (
            patch(__package__ + ".bridge609.spot_state", return_value=empty) as spot,
            patch(
                __package__ + ".bridge609.millis",
                side_effect=[0, 60000, 120000, 180000, 180001, 180002, 180003],
            ),
        ):
            for _ in range(3):
                c.cash_snapshot(max_age_ms=180000)
            self.assertEqual(spot.call_count, 1)
            c.cash_snapshot(max_age_ms=180000)
            self.assertEqual(spot.call_count, 2)
            c.cash_snapshot(force=True, max_age_ms=180000)
            self.assertEqual(spot.call_count, 3)
            c.spot.db.total_changes += 1
            spot.return_value = dict(empty, working=True)
            c.cash_snapshot(max_age_ms=180000)
            c.cash_snapshot(max_age_ms=180000)
            self.assertEqual(spot.call_count, 5)

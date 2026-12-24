from decimal import Decimal as D
from unittest import TestCase
from unittest.mock import Mock
from threading import Event
from .cycle609 import Cycle, notify_fills, spot_leg
from .executor import Executor
from .stream609 import Stream, KEY
from .watch609 import seed
from .spot import SpotExecutor
from .bridge609 import AccountClock
from .state609 import history


class TestCycle(TestCase):
    def setUp(self):
        self.f = Executor(Mock(scope="f"), ":memory:")
        self.s = SpotExecutor(Mock(scope="s"), ":memory:")
        self.addCleanup(self.f.book.db.close)
        self.addCleanup(self.s.db.close)
        self.a = AccountClock(self.f, Mock(), self.s, 500)
        self.cash = dict(free_cash=D(100), free_base=D(0), working=False)
        self.a.snapshot = Mock(return_value=(seed(), [], self.cash))
        self.cut = Mock(return_value=True)
        self.worker = Cycle(self.a, Mock(), Mock(), self.cut, lambda: 0, Event(), lambda: 2000)
        self.worker.recover = Mock()
        self.worker.initialize(40)
        self.stream = Stream(1000)
        self.stream.asof = 1000
        self.stream.engine = Mock()
        from types import SimpleNamespace

        self.stream.engine.books = {s: SimpleNamespace() for s in ("LONG", "SHORT")}
        self.stream.engine.limits = {"SHORT": 20}
        self.stream.engine.hedge_tape_decision_clocks.return_value = [1000]
        self.order = dict(
            target_quantity=32.54,
            limit_price=37.80,
            execution="aggressive",
            ttl_ms=10000,
            delay_ms=1000,
        )
        self.stream.engine.select_hedge_tape_clock_orders.return_value = {
            KEY: {"SHORT": self.order}
        }

    def test_expired_before_recovery_only(self):
        from .cycle609 import ExpiredInput

        w = self.worker
        w.clock = lambda: 6000
        w.recover.reset_mock()
        with self.assertRaises(ExpiredInput):
            w(self.stream, 1000, 38)
        w.recover.assert_not_called()
        w.route.dispatch.assert_not_called()
        self.assertFalse(w.failed)
        self.assertIsNone(w.db.execute("SELECT t FROM decisions").fetchone())
        w.failed = True
        with self.assertRaisesRegex(ValueError, "clock blocked"):
            w(self.stream, 1000, 38)

    def test_stagger_flat_reads_across_first_close(self):
        w = self.worker
        self.a.cash_snapshot = Mock(return_value=self.cash)
        self.a.snapshot.reset_mock()
        for at in [10250, 11000, 40250, 41000]:
            w.clock = lambda: at
            w.refresh_flat(-1)
        self.a.cash_snapshot.assert_called_once_with(max_age_ms=180000)
        self.a.snapshot.assert_called_once()
        w.clock = lambda: 63300
        self.stream.asof = 60000
        self.stream.engine.hedge_tape_decision_clocks.return_value = [60000]
        self.stream.engine.select_hedge_tape_clock_orders.return_value = {}
        w(self.stream, 60000, 38)
        self.a.snapshot.assert_called_once()
        w.clock = lambda: 70250
        w.refresh_flat(-1)
        self.a.cash_snapshot.assert_called_once()
        w.last = 70000
        w.refresh_flat(-1)
        self.assertEqual(self.a.cash_snapshot.call_count, 2)
        self.assertEqual(w.idle[0], 40250)
        w.route.dispatch.assert_not_called()

    def test_cached_entry_still_rechecks_account(self):
        w = self.worker
        w.idle = (500, seed(), self.cash)
        self.a.snapshot.reset_mock()
        self.a.snapshot.return_value = seed(), [], dict(self.cash, working=True)
        with self.assertRaisesRegex(ValueError, "idle account changed"):
            w(self.stream, 1000, 38)
        self.a.snapshot.assert_called_once_with(38, 0, force_spot=True)
        w.route.dispatch.assert_not_called()

    def test_refresh_never_hides_exposure(self):
        w = self.worker
        w.clock = lambda: 40001
        w.exit_only = True
        self.a.snapshot.reset_mock()
        w.refresh_flat(-1)
        self.a.snapshot.assert_not_called()
        w.exit_only = False
        self.a.snapshot.return_value = seed(), [(1, 39999, {})], self.cash
        with self.assertRaisesRegex(ValueError, "unexpected futures"):
            w.refresh_flat(-1)
        self.assertIsNone(w.idle)

    def test_flat_cadence_lease_requires_verified_idle_scope(self):
        w = self.worker
        self.f.slot = Mock()
        self.f.slot.ledger.pending_client_id.return_value = None
        self.a.binding.stable.return_value = True
        self.assertEqual(w.flat_cadence_until(), 62000)
        for attr, value in (("failed", True), ("exit_only", True), ("long_order", object())):
            with self.subTest(attr=attr):
                old = getattr(w, attr)
                setattr(w, attr, value)
                self.assertEqual(w.flat_cadence_until(), 0)
                setattr(w, attr, old)
        w.clock = lambda: 62000
        self.assertEqual(w.flat_cadence_until(), 0)
        w.clock = lambda: 3000
        self.f.slot.ledger.pending_client_id.return_value = "pending"
        self.assertEqual(w.flat_cadence_until(), 0)
        self.f.slot.ledger.pending_client_id.return_value = None
        w.db.execute("INSERT INTO decisions VALUES(2500,'started')")
        self.assertEqual(w.flat_cadence_until(), 0)
        w.db.execute("UPDATE decisions SET status='complete'")
        self.a.binding.stable.return_value = False
        self.assertEqual(w.flat_cadence_until(), 0)
        self.a.binding.stable.return_value = True
        w.idle = (2000, dict(seed(), positions={KEY: {"SHORT": {"size": 1}}}), self.cash)
        self.assertEqual(w.flat_cadence_until(), 0)
        w.idle = (2000, seed(), dict(self.cash, working=True))
        self.assertEqual(w.flat_cadence_until(), 0)

    def test_flat_read_cooldown_is_not_an_interrupted_decision(self):
        from .cycle609 import FlatReadCooldown
        from freqtrade.request_guard_core import SharedCooldown

        w = self.worker
        w.clock = lambda: 10250
        self.a.cash_snapshot = Mock(side_effect=SharedCooldown("no request sent"))
        self.f.slot = Mock()
        self.f.slot.ledger.pending_client_id.return_value = None
        self.a.binding.stable.return_value = True
        with self.assertRaises(FlatReadCooldown):
            w.refresh_flat(-1)
        self.assertIsNone(w.idle)
        self.assertFalse(w.failed)
        w.route.dispatch.assert_not_called()
        self.assertEqual(w.db.execute("SELECT * FROM decisions").fetchall(), [])

    def test_flat_read_cooldown_with_pending_intent_is_hard_stop(self):
        from freqtrade.request_guard_core import SharedCooldown

        w = self.worker
        w.clock = lambda: 10250
        self.a.cash_snapshot = Mock(side_effect=SharedCooldown("no request sent"))
        self.f.slot = Mock()
        self.f.slot.ledger.pending_client_id.return_value = None
        self.a.binding.stable.return_value = True
        self.f.book.db.execute(
            "INSERT INTO intents VALUES('x','{\"side\":\"BUY\"}',12000,'uncertain',1000)"
        )
        with self.assertRaises(SharedCooldown):
            w.refresh_flat(-1)
        self.assertIsNone(w.idle)
        w.route.dispatch.assert_not_called()

    def test_flat_read_cooldown_with_reservation_is_hard_stop(self):
        from freqtrade.request_guard_core import SharedCooldown

        w = self.worker
        w.clock = lambda: 10250
        self.a.cash_snapshot = Mock(side_effect=SharedCooldown("no request sent"))
        self.f.slot = Mock()
        self.f.slot.ledger.pending_client_id.return_value = "pending"
        self.a.binding.stable.return_value = True
        with self.assertRaises(SharedCooldown):
            w.refresh_flat(-1)
        self.assertIsNone(w.idle)
        w.route.dispatch.assert_not_called()

    def test_decision_cooldown_is_not_retried(self):
        from freqtrade.request_guard_core import SharedCooldown

        w = self.worker
        w.route.dispatch.side_effect = SharedCooldown("no request sent")
        with self.assertRaises(SharedCooldown):
            w(self.stream, 1000, 38)
        self.assertTrue(w.failed)
        self.assertEqual(w.db.execute("SELECT * FROM decisions").fetchall(), [(1000, "started")])
        with self.assertRaises(ValueError):
            w.initialize(38)
        w.route.dispatch.assert_called_once()

    def test_route_and_dedupe(self):
        w = self.worker
        w(self.stream, 1000, 38)
        e = w.route.dispatch.call_args.args[0]
        self.assertEqual((e["entry_leverage"], e["quantity"], e["side"]), (20, "32.54", "sell"))
        self.assertEqual(history(self.f.book.db)[0], 0)
        with self.assertRaises(ValueError):
            w(self.stream, 1000, 38)
        w.route.dispatch.assert_called_once()
        self.s.venue.request.assert_not_called()

    def test_expired_flat_entry_before_route(self):
        w = self.worker
        w.clock = Mock(side_effect=[2000, 2000, 11000, 11000])
        w(self.stream, 1000, 38)
        w.route.dispatch.assert_not_called()
        self.assertEqual(
            w.db.execute("SELECT * FROM skipped_entries").fetchall(),
            [(1000, "SHORT", 11000, 11000)],
        )
        self.assertEqual(w.db.execute("SELECT * FROM decisions").fetchall(), [(1000, "complete")])
        w.clock = lambda: 12000
        w.initialize(38)
        self.assertEqual(w.last, 1000)
        with self.assertRaisesRegex(ValueError, "clock blocked"):
            w(self.stream, 1000, 38)

    def test_route_expiry_while_flat(self):
        from .route609 import BeforeSubmitExpiry

        w = self.worker
        w.route.dispatch.side_effect = BeforeSubmitExpiry(11001)
        w(self.stream, 1000, 38)
        self.assertEqual(w.last, 1000)
        self.assertFalse(w.failed)
        self.assertFalse(w.db.execute("SELECT * FROM intents").fetchall())

    def test_expired_reduction_still_blocks(self):
        from .route609 import BeforeSubmitExpiry

        w = self.worker
        self.a.snapshot.return_value = (
            dict(seed(), positions={KEY: {"SHORT": {"size": 40}}}),
            [],
            self.cash,
        )
        w.route.dispatch.side_effect = BeforeSubmitExpiry(11001)
        with self.assertRaises(BeforeSubmitExpiry):
            w(self.stream, 1000, 38)
        self.assertTrue(w.failed)
        self.assertFalse(w.db.execute("SELECT * FROM skipped_entries").fetchall())

    def test_uncertain_no_retry(self):
        w = self.worker
        w.route.dispatch.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            w(self.stream, 1000, 38)
        with self.assertRaises(ValueError):
            w.initialize(38)
        with self.assertRaises(ValueError):
            w(self.stream, 1000, 38)
        w.route.dispatch.assert_called_once()

    def test_cutover_lost(self):
        self.cut.return_value = False
        with self.assertRaises(ValueError):
            self.worker(self.stream, 1000, 38)
        self.worker.route.dispatch.assert_not_called()

    def test_spot_budget(self):
        def leg(side, q, held=0):
            return spot_leg(
                dict(side=side, quantity=q, position_side="LONG", limit_price=40),
                D(held),
                D("1.75"),
                100,
                40,
            )

        self.assertEqual(leg("buy", 20)["quantity"], "2.496")
        self.assertEqual(leg("sell", 1, 2)["quantity"], "0.875")
        self.assertIsNone(leg("buy", 0.001))
        with self.assertRaises(ValueError):
            leg("sell", 2, 1)

    def test_fills_at_separate_times(self):
        self.stream.last = 0
        state = dict(seed(), positions={KEY: {"SHORT": dict(size=1.0)}})
        fills = [
            (i, t, dict(position_side="SHORT", signed_quantity=-0.5, action=action))
            for i, t, action in [(1, 10, "open"), (2, 11, "increase")]
        ]
        cb = self.stream.engine.select_hedge_tape_orders
        cb.return_value = {}
        self.assertEqual(notify_fills(self.stream, 20, state, fills, None), (2, {}))
        self.assertEqual(
            [c.args[1]["positions"][KEY]["SHORT"]["size"] for c in cb.call_args_list], [0.5, 1]
        )
        with self.assertRaises(ValueError):
            notify_fills(self.stream, 20, state, fills, 1)
        with self.assertRaises(ValueError):
            notify_fills(self.stream, 10, state, fills, None)

    def test_cancel_race(self):
        self.worker.cancel_working = Mock()
        st = dict(seed(), pending_orders={KEY: {"SHORT": {}}})
        self.a.snapshot.side_effect = [(st, [], self.cash), (seed(), [(1, 2000, {})], self.cash)]
        with self.assertRaises(ValueError):
            self.worker(self.stream, 1000, 38)
        self.worker.route.dispatch.assert_not_called()

    def test_shutdown_entry_only(self):
        import json

        for key, flag in [("open", "false"), ("exit", "true")]:
            q = dict(
                side="BUY" if key == "open" else "SELL",
                symbol="SOXLUSDT",
                newClientOrderId=key,
                reduceOnly=flag,
                timeInForce="GTC",
            )
            self.f.book.db.execute(
                "INSERT INTO intents VALUES(?,?,10000,'NEW',1)", (key, json.dumps(q))
            )
        for side in ("BUY", "SELL"):
            q = dict(symbol="SOXLBUSDT", newClientOrderId=side, side=side)
            self.s.db.execute(
                "INSERT INTO spot VALUES(?,?,10000,0,NULL,'[]')", (side, json.dumps(q))
            )
        self.f.cancel = Mock(return_value=(Mock(can_release_order=True), []))
        self.s.cancel = Mock(return_value=True)
        self.worker.shutdown()
        self.f.cancel.assert_called_once_with("open")
        self.s.cancel.assert_called_once_with("BUY")
        self.f.cancel.side_effect = TimeoutError()
        with self.assertRaises(RuntimeError):
            self.worker.shutdown()
        self.assertEqual(self.s.cancel.call_count, 2)

    def test_shutdown_exposure(self):
        self.f.position = Mock(return_value=1)
        with self.assertRaisesRegex(RuntimeError, "exposure"):
            self.worker.shutdown()

    def test_delayed_long_partials(self):
        w = self.worker
        w.mirror = Mock(return_value=True)
        f = w.future
        f.position = Mock()
        f.book._intent = Mock(
            return_value=({"side": "SELL", "reduceOnly": "true"}, "PARTIALLY_FILLED", 0)
        )
        f.book.fills = Mock()
        w.long_order = (
            "id",
            dict(side="sell", quantity="2", expire_at_ms=3000, tape_order_id="x"),
            D(2),
            D(0),
        )
        for total in (0, 1, 1, 2):
            f.position.return_value = D(2 - total)
            f.book.fills.return_value = {1: Mock(quantity=D(total))}
            w.follow_long()
        self.assertEqual(
            [(c.args[0]["quantity"], c.args[1]) for c in w.mirror.call_args_list],
            [("1", 2), ("1", 1)],
        )
        self.assertEqual(len({c.args[0]["tape_order_id"] for c in w.mirror.call_args_list}), 2)
        f.position.return_value = 1
        with self.assertRaises(ValueError):
            w.follow_long()

    def test_expired_fill_no_chase(self):
        w = self.worker
        w.mirror = Mock()
        w.long_order = ("id", dict(side="buy", quantity="1", expire_at_ms=2000), D(0), D(0))
        w.future.book._intent = Mock(
            return_value=({"side": "BUY", "reduceOnly": "false"}, "FILLED", 0)
        )
        w.future.book.fills = Mock(return_value={1: Mock(quantity=D(1))})
        w.future.position = Mock(return_value=D(1))
        w.follow_long()
        w.mirror.assert_not_called()
        self.assertIsNone(w.long_order)

    def test_orphan_spot_blocks_short(self):
        self.cash["free_base"] = D(1)
        with self.assertRaisesRegex(ValueError, "unmatched spot"):
            self.worker(self.stream, 1000, 38)
        self.worker.route.dispatch.assert_not_called()

    def test_restart_owns_short_and_refuses_add(self):
        w = self.worker
        w(self.stream, 1000, 38)
        self.a.binding.settings.config.return_value = ("ISOLATED", 20)
        st = dict(seed(), positions={KEY: {"SHORT": dict(size=1)}})
        self.a.snapshot.return_value = st, [], self.cash
        self.f.position = Mock(return_value=D(-1))
        w.initialize(38)
        self.assertTrue(w.exit_only)
        self.assertEqual(w.saved[0], {"SHORT": 20})
        w.replace(self.stream, 2000, 38, st, self.cash, None, {KEY: {"SHORT": self.order}})
        w.route.dispatch.assert_called_once()
        self.a.binding.settings.config.return_value = ("ISOLATED", 12)
        with self.assertRaisesRegex(ValueError, "leverage"):
            w.initialize(38)

    def test_restart_corrupt(self):
        self.worker(self.stream, 1000, 38)
        self.f.book.db.execute("UPDATE native_checkpoint SET payload='{}'")
        with self.assertRaisesRegex(ValueError, "integrity"):
            self.worker.initialize(38)

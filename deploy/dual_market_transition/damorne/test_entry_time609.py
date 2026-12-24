"""Offline receipt-backed tests. No exchange/session/network access."""

import json
from decimal import Decimal as D
from threading import Event
from unittest import TestCase
from unittest.mock import Mock

import pandas as pd

from .bridge609 import AccountClock
from .cycle609 import Cycle
from .executor import Executor, SYMBOL
from .spot import SpotExecutor
from .state609 import native_state
from .stream609 import Stream, KEY


class EntryTimeTest(TestCase):
    # A UTC minute boundary.
    START = 1797941400000

    def setUp(self):
        self.future = Executor(Mock(scope="futures"), ":memory:")
        self.spot = SpotExecutor(Mock(scope="spot"), ":memory:")
        self.addCleanup(self.future.book.db.close)
        self.addCleanup(self.spot.db.close)
        self.db = self.future.book.db

    def receipt(self, key, tid, t, side, qty, *, reduce=False, total=None, status="FILLED"):
        """Persist the same receipt shape produced by Receipts.apply."""
        q = dict(
            symbol=SYMBOL,
            side=side,
            reduceOnly=str(reduce).lower(),
            newClientOrderId=key,
            timeInForce="GTC",
            quantity=total or qty,
            price="50",
        )
        self.db.execute(
            "INSERT INTO intents VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state",
            (key, json.dumps(q), t + 5000, status, t),
        )
        row = dict(
            id=tid,
            symbol=SYMBOL,
            orderId=int(key),
            time=t,
            qty=qty,
            price="50",
            commission="0.001",
            commissionAsset="USDT",
            realizedPnl="0",
            maker=True,
        )
        self.db.execute("INSERT INTO executions VALUES(?,?,?)", (tid, key, json.dumps(row)))

    def snapshot(self, cursor=None):
        size = self.future.position()
        risk = (
            [
                dict(
                    symbol=SYMBOL,
                    positionSide="BOTH",
                    positionAmt=str(size),
                    entryPrice="50",
                    positionInitialMargin=str(abs(size) * D("2.5")),
                    unRealizedProfit="0",
                )
            ]
            if size
            else []
        )
        orders = []
        for key, raw in self.db.execute(
            "SELECT id,decision FROM intents WHERE state IN ('NEW','PARTIALLY_FILLED')"
        ):
            q = json.loads(raw)
            filled = sum((f.quantity for f in self.future.book.fills(key).values()), D(0))
            orders.append(
                dict(
                    symbol=SYMBOL,
                    clientOrderId=key,
                    side=q["side"],
                    price=q["price"],
                    origQty=q["quantity"],
                    executedQty=str(filled),
                    reduceOnly=q["reduceOnly"] == "true",
                )
            )
        return native_state(self.future, risk, orders, 50, 90, 0, cursor)

    def test_first_fill_clock_survives_cursor_add_reduce_and_reopen(self):
        t = self.START
        self.assertEqual(self.snapshot()[0]["position_entry_times"], {KEY: {}})
        self.receipt("1", 1, t + 1234, "SELL", ".04", total=".12", status="PARTIALLY_FILLED")
        self.assertEqual(
            self.snapshot()[0]["position_entry_times"][KEY]["SHORT"],
            pd.Timestamp(t + 1234, unit="ms"),
        )
        self.receipt("1", 2, t + 2345, "SELL", ".08", total=".12")
        self.receipt("2", 3, t + 3000, "SELL", ".02")
        self.receipt("3", 4, t + 4000, "BUY", ".03", reduce=True)
        state, events = self.snapshot(4)
        self.assertEqual(events, [])
        self.assertEqual(
            state["position_entry_times"][KEY]["SHORT"], pd.Timestamp(t + 1234, unit="ms")
        )
        self.receipt("4", 5, t + 5000, "BUY", ".11", reduce=True)
        self.assertEqual(self.snapshot(5)[0]["position_entry_times"], {KEY: {}})
        self.receipt("5", 6, t + 6000, "BUY", ".1")
        self.assertEqual(
            self.snapshot(6)[0]["position_entry_times"],
            {KEY: {"LONG": pd.Timestamp(t + 6000, unit="ms")}},
        )
        self.receipt("6", 7, t + 7000, "SELL", ".1", reduce=True)
        self.receipt("7", 8, t + 8000, "SELL", ".1")
        self.assertEqual(
            self.snapshot(8)[0]["position_entry_times"],
            {KEY: {"SHORT": pd.Timestamp(t + 8000, unit="ms")}},
        )

    def ingest(self, stream, tick, *, entry=False):
        minute = tick // 60000 * 60000
        ix = pd.date_range(
            end=pd.Timestamp(minute - 60000, unit="ms", tz="UTC"), periods=2881, freq="min"
        )
        bars = pd.DataFrame(
            dict(open=50.0, high=50.1, low=49.9, close=50.0, volume=100.0), index=ix
        )
        regime = pd.DataFrame({"allowed": [False]}, index=[minute])
        frames = dict(
            bullish=regime,
            bearish=regime,
            trial_market=pd.DataFrame(
                [dict(sent=tick, entry=True, px=50.0)] if entry else [],
                columns=["sent", "entry", "px"],
            ),
            gap=pd.DataFrame(columns=["sent", "side", "mechanism", "px"]),
            confirm=pd.DataFrame(columns=["t", "last", "edge"]),
            spreads=pd.DataFrame(dict(t=[minute], spread=[0.0])),
            bid_seconds=pd.DataFrame(dict(t=[tick], px=[50.0])),
            confirmed=pd.DataFrame(dict(t=[tick], px=[50.0])),
            impulse_session_low=pd.DataFrame(columns=["t"]),
            rearm_session_low=pd.DataFrame(columns=["t", "side"]),
        )
        stream.ingest(bars, frames, tick)

    def test_real_cycle_ordinary_short_partial_full_and_restart_exit(self):
        self.exercise_cycle(partial=True)

    def test_real_cycle_ordinary_short_full_first_fill_and_restart_exit(self):
        self.exercise_cycle(partial=False)

    def exercise_cycle(self, *, partial):
        t0 = self.START
        now = t0 - 1000
        binding = Mock()
        binding.settings.config.return_value = ("ISOLATED", 25)
        cash = dict(free_cash=D(100), free_base=D(0), working=False)

        def clock():
            return now

        def new_worker():
            account = AccountClock(self.future, binding, self.spot, t0)
            account.snapshot = Mock(
                side_effect=lambda *a, **kw: (*self.snapshot(account.cursor), cash)
            )
            worker = Cycle(account, Mock(), Mock(), lambda: True, lambda: 0, Event(), clock)
            worker.recover = Mock()
            worker.initialize(50)
            return worker

        worker = new_worker()
        stream = Stream(t0)
        self.ingest(stream, t0, entry=True)
        now = t0 + 1000
        worker(stream, t0, 50)
        opening = worker.route.dispatch.call_args.args[0]
        self.assertEqual(
            (opening["position_side"], opening["side"], opening["entry_leverage"]),
            ("SHORT", "sell", 25),
        )

        first = ".04" if partial else opening["quantity"]
        self.receipt(
            "1",
            1,
            t0 + 1234,
            "SELL",
            first,
            total=opening["quantity"],
            status="PARTIALLY_FILLED" if partial else "FILLED",
        )
        self.ingest(stream, t0 + 10000)
        now = t0 + 11000
        worker(stream, t0 + 10000, 50)
        self.assertEqual(worker.account.cursor, 1)
        self.assertEqual(stream.engine.books["SHORT"].probe, D(first))
        self.assertFalse(stream.engine.books["SHORT"].small)
        self.assertIsNone(stream.engine.books["SHORT"].extra)
        worker.route.dispatch.assert_called_once()

        if partial:
            remaining = str(D(opening["quantity"]) - D(".04"))
            self.receipt("1", 2, t0 + 11234, "SELL", remaining, total=opening["quantity"])
        cursor = 2 if partial else 1
        self.ingest(stream, t0 + 20000)
        now = t0 + 21000
        worker(stream, t0 + 20000, 50)
        self.assertEqual(worker.account.cursor, cursor)
        self.assertEqual(stream.engine.books["SHORT"].probe, D(opening["quantity"]))
        worker.route.dispatch.assert_called_once()

        # Actual checkpoint/restore entry point with a fresh worker and stream.
        # A clock before 5 minutes from FIRST fill must not exit (price unchanged).
        w2 = new_worker()
        self.assertTrue(w2.exit_only)
        s2 = Stream(t0)
        self.ingest(s2, t0 + 300000)
        now = t0 + 301000
        w2(s2, t0 + 300000, 50)
        w2.route.dispatch.assert_not_called()
        self.assertEqual(s2.engine.books["SHORT"].probe, D(opening["quantity"]))
        self.assertFalse(s2.engine.books["SHORT"].small)
        self.assertEqual(w2.account.cursor, cursor)

        # The first 10s clock after 5 minutes from FIRST fill is eligible.
        # It is still before 5 minutes from the last partial fill.
        self.ingest(s2, t0 + 310000)
        now = t0 + 311000
        w2(s2, t0 + 310000, 50)
        closing = w2.route.dispatch.call_args.args[0]
        self.assertEqual(
            (
                closing["position_side"],
                closing["side"],
                closing["quantity"],
                closing["entry_leverage"],
            ),
            ("SHORT", "buy", opening["quantity"], None),
        )
        self.assertEqual(
            w2.db.execute("SELECT status FROM decisions ORDER BY t").fetchall(), [("complete",)] * 5
        )
        self.future.venue.request.assert_not_called()
        self.spot.venue.request.assert_not_called()

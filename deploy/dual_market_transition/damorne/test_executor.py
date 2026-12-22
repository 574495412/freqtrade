import tempfile, unittest
from pathlib import Path
from unittest.mock import Mock
from dataclasses import replace
from decimal import Decimal as D
from .executor import Executor, Binance, ORDER, SYMBOL
from .journal import Snapshot


class TestExecution(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.db"
        self.venue = Mock(scope="test")
        self.now = 1000
        self.open()
        self.x = Snapshot(
            SYMBOL, 0, 0, 0, 0, 200, 200, 50, 10, True, True, True, True, True, 1000, D(".0008")
        )
        self.e = dict(
            event_type="tape_order_submitted",
            symbol="SOXL-USDT",
            position_side="SHORT",
            side="sell",
            limit_price=50,
            quantity=0.12,
            active_after_ms=1000,
            expire_at_ms=5000,
            tape_order_id=5,
            entry_leverage=10,
            execution="passive",
        )

    def open(self):
        self.a = Executor(self.venue, self.path, lambda: self.now, slot=Mock())
        self.addCleanup(self.a.book.db.close)

    def send(self, **kw):
        return self.a.submit(
            self.e, self.x, **dict({"leo_free": 100, "remaining_budget": 200}, **kw)
        )

    def lost(self):
        self.venue.request.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.send()
        q = self.venue.request.call_args.args[2]
        self.k = q["newClientOrderId"]
        self.p = dict(
            symbol=SYMBOL,
            side="SELL",
            positionSide="BOTH",
            type="LIMIT",
            timeInForce="GTX",
            clientOrderId=self.k,
            orderId=10,
            origQty="0.12",
            price="50",
            executedQty=".04",
            reduceOnly=False,
            status="PARTIALLY_FILLED",
        )
        self.t = dict(
            symbol=SYMBOL,
            positionSide="BOTH",
            side="SELL",
            buyer=False,
            maker=True,
            id=12,
            time=1010,
            orderId=10,
            qty=".04",
            price="50",
            commission="0.0008",
            commissionAsset="USDT",
            realizedPnl="0",
        )

    def test_recover_partial_then_cancel(self):
        self.lost()
        self.a.book.db.close()
        self.open()
        self.now = 5001
        with self.assertRaises(ValueError):
            self.send()
        c = dict(self.p, status="CANCELED")
        self.venue.request.side_effect = [self.p, [self.t], self.p, {}, c, [self.t], c]
        self.a.recover()
        self.assertEqual(self.a.position(), D("-.04"))
        self.assertEqual(
            [x.args[0] for x in self.venue.request.call_args_list],
            ["POST", "GET", "GET", "GET", "DELETE", "GET", "GET", "GET"],
        )
        self.assertEqual(self.a.journal.due(self.now), [])

    def test_wrong_order_or_missing_fill(self):
        self.lost()
        for trades in [[], [dict(self.t, symbol="HYPEUSDT")]]:
            self.venue.request.side_effect = [self.p, trades, self.p]
            with self.assertRaises(ValueError):
                self.a.refresh(self.k)
            self.assertEqual(self.a.book.unresolved(), [self.k])
        self.assertEqual(self.a.position(), 0)

    def test_no_foreign_risk(self):
        with self.assertRaises(ValueError):
            self.a.cancel("leo")
        for args in [dict(leo_free=0), dict(remaining_budget=0)]:
            with self.assertRaises(ValueError):
                self.send(**args)
        self.e["quantity"] = 20
        with self.assertRaises(ValueError):
            self.send()
        self.x = replace(self.x, position=-20)
        self.e["side"] = "buy"
        with self.assertRaises(ValueError):
            self.send()
        self.venue.request.assert_not_called()

    def test_wire_scope(self):
        session = Mock()
        client = Binance(session, dict(key="fake", secret="test"), guard=Mock())
        with self.assertRaises(PermissionError):
            client.request("POST", ORDER, dict(symbol=SYMBOL))
        client.writes = True
        for q in [dict(symbol="HYPEUSDT"), dict(symbol=SYMBOL, origClientOrderId="leo")]:
            with self.assertRaises(ValueError):
                client.request("DELETE", ORDER, q)
        session.request.assert_not_called()

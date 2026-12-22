import unittest
from unittest.mock import Mock
from decimal import Decimal as D
from .spot import SpotExecutor, Spot, PAIR, ORDER


class SpotTest(unittest.TestCase):
    def setUp(self):
        self.v = Mock(scope="spot")
        self.a = SpotExecutor(self.v, ":memory:", lambda: 1000)
        self.addCleanup(self.a.db.close)
        self.e = dict(
            event_type="tape_order_submitted",
            symbol="SOXL-USDT",
            position_side="LONG",
            side="buy",
            quantity=0.2,
            limit_price=39,
            active_after_ms=1000,
            expire_at_ms=4000,
            tape_order_id=3,
            execution="aggressive",
        )
        self.x = dict(
            bid=38.98,
            ask=38.99,
            free_cash=1000,
            free_base=10,
            available_budget=200,
            observed_ms=950,
            cutover=True,
            feed_ok=True,
        )

    def test_no_foreign_sell_or_short(self):
        for kw in [
            dict(side="sell"),
            dict(position_side="SHORT"),
            dict(quantity=3),
            dict(quantity=0.1),
            dict(symbol="UNI-USDT"),
            dict(limit_price=38),
        ]:
            with self.assertRaises(ValueError):
                self.a.submit(dict(self.e, **kw), **self.x)
        self.v.request.assert_not_called()

    def test_unknown_and_fee(self):
        self.v.request.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.a.submit(self.e, **self.x)
        with self.assertRaises(ValueError):
            self.a.submit(self.e, **self.x)
        q = self.v.request.call_args.args[2]
        k = q["newClientOrderId"]
        o = dict(
            symbol=PAIR,
            side="BUY",
            type="LIMIT",
            clientOrderId=k,
            price="39",
            origQty="0.2",
            executedQty="0.2",
            orderId=123,
            status="FILLED",
            cummulativeQuoteQty="7.8",
        )
        f = dict(
            symbol=PAIR,
            orderId=123,
            id=42,
            isBuyer=True,
            price="39",
            qty="0.2",
            quoteQty="7.8",
            commissionAsset="SOXLB",
            commission="0.0002",
        )
        self.v.request.side_effect = [o, [], o, o, [f], o]
        with self.assertRaises(ValueError):
            self.a.recover()
        self.a.recover()
        self.assertEqual(self.a.balances(), (D(".1998"), D("7.8")))
        self.v.request.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.a.submit(dict(self.e, tape_order_id=8, side="sell", limit_price=38.98), **self.x)
        self.assertEqual(self.v.request.call_args.args[2]["quantity"], "0.199")

    def test_exit_minimum(self):
        self.a.balances = Mock(return_value=(D(".11"), D("5.0556")))
        e = dict(self.e, side="sell", quantity=".11", limit_price="45.06")
        with self.assertRaisesRegex(ValueError, "below executable"):
            self.a.submit(e, **dict(self.x, bid="45.44", ask="45.46"))
        self.v.request.assert_not_called()
        self.v.request.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.a.submit(e, **dict(self.x, bid="45.46", ask="45.47"))
        self.assertEqual(self.v.request.call_args.args[2]["price"], "45.46")

    def test_scope(self):
        s = Mock()
        a = Spot(s, dict(key="stub", secret="stub"), guard=Mock())
        with self.assertRaises(PermissionError):
            a.request("POST", ORDER, dict(symbol=PAIR))
        with self.assertRaises(ValueError):
            a.request("GET", ORDER, dict(symbol="SOXLUSDT"))
        s.request.assert_not_called()

    def test_spot_ownership_budget(self):
        from .state609 import spot_state
        from .executor import millis

        self.v.__class__ = Spot
        account = dict(
            canTrade=True, balances=[dict(asset="USDT", free="800"), dict(asset="UNI", free="42")]
        )
        self.v.request.side_effect = [[], account, []]
        self.assertEqual(
            spot_state(self.a, millis() - 2000), dict(free_cash=D(100), free_base=0, working=False)
        )
        account["balances"].append(dict(asset="SOXLB", free="1", locked="0"))
        self.v.request.side_effect = [[], account]
        with self.assertRaises(ValueError):
            spot_state(self.a, millis() - 2000)

from unittest import TestCase
from unittest.mock import Mock
from .feedback import compare_fills, read_fills, refresh_owned, millis
from .spot import Spot, SpotExecutor, PAIR
from .executor import Binance, SYMBOL


class FeedbackTest(TestCase):
    def setUp(self):
        self.t = millis() - 2000
        self.r = dict(
            symbol=SYMBOL,
            id=8,
            orderId=9,
            price="43",
            qty="1",
            commission="0.01",
            commissionAsset="USDT",
            maker=True,
            realizedPnl="0",
            time=self.t + 1,
        )

    def test_replay(self):
        a = Mock(spec=Binance)
        a.request.return_value = [self.r]
        rows = read_fills(a, self.t)
        compare_fills([dict(self.r, price="43.000")], rows, self.t, False)
        for r in (
            [],
            [dict(self.r, price="44")],
            [dict(self.r, orderId=10)],
            [dict(self.r, commission="0")],
        ):
            with self.assertRaises(ValueError):
                compare_fills(r, rows, self.t, False)

    def test_scope_and_truncation(self):
        a = Mock(spec=Binance)
        for rows in (
            [self.r] * 1000,
            [self.r] * 2,
            [dict(self.r, symbol="HYPEUSDT")],
            [dict(self.r, qty="NaN")],
        ):
            a.request.return_value = rows
            with self.assertRaises(ValueError):
                read_fills(a, self.t)

    def test_unowned_spot(self):
        a = Mock(spec=Spot, scope="test")
        e = SpotExecutor(a, ":memory:")
        self.addCleanup(e.db.close)
        a.request.return_value = []
        self.assertEqual(refresh_owned(e, self.t), e.balances())
        a.request.return_value = [dict(self.r, symbol=PAIR)]
        with self.assertRaises(ValueError):
            refresh_owned(e, self.t)
        self.assertTrue(all(c.args[0] == "GET" for c in a.request.call_args_list))

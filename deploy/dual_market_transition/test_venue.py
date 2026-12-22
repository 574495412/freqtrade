import unittest
from unittest.mock import patch
from deploy.dual_market_transition import venue


class TestVenue(unittest.TestCase):
    def test_checked(self):
        def observe(market, path):
            self.assertEqual(market, "spot")
            self.assertTrue(path.is_dir())
            return dict(
                methods=["GET"],
                orders_submitted=0,
                orders_cancelled=0,
                native_open_trade_count=1,
                exchange_open_order_count=0,
            )

        with patch.object(venue, "report", return_value={"pid": 3}):
            self.assertEqual(venue.check("spot", observe)["ledger"], 1)
        with patch.object(venue, "report", side_effect=[1, 2]):
            self.assertRaises(ValueError, venue.check, "spot", observe)


class TestDetails(unittest.TestCase):
    def test_inventory(self):
        from deploy.dual_market_transition.detail import compare

        spot = compare(
            "spot",
            [("UNI/USDT", 1, 0)],
            dict(
                balances=[
                    dict(asset="UNI", free=".5", locked=".49"),
                    dict(asset="ABC", free="1", locked="0"),
                ]
            ),
        )
        self.assertEqual((spot["extra"], spot["size_diff"]), (1, 1))
        f = compare(
            "futures",
            [("ETH/USDT:USDT", 1, 1)],
            dict(positions=[dict(symbol="ETHUSDT", positionAmt="-1")]),
        )
        self.assertEqual((f["extra"], f["size_diff"], f["absent"]), (0, 0, 0))

    def test_ownership(self):
        import tempfile, sqlite3
        from pathlib import Path
        from deploy.dual_market_transition.ownership import reconcile

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "test.db"
            db = sqlite3.connect(p)
            db.executescript("""create table grid_state(singleton,symbol,quantity);
            insert into grid_state values(1,'HYPEUSDT','1.00');
            create table orders(client_id,broker_order_id,released);
            insert into orders values('a',4,0),('b',9,1);""")
            db.close()
            pos = [dict(symbol="HYPEUSDT", positionAmt="1")]
            orders = [dict(symbol="HYPEUSDT", clientOrderId="a", orderId=4)]
            self.assertTrue(all(reconcile(p, pos, orders).values()))
            orders[0]["orderId"] = 3
            self.assertFalse(reconcile(p, pos, orders)["orders"])
            self.assertFalse(reconcile(p, [], orders)["position"])

import unittest, tempfile
from dataclasses import replace
from .journal import Snapshot, Journal, D
from .oneway_orders import cancel_first


class Orders(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.path = self.t.name + "/orders.sqlite"
        self.j = Journal(self.path, "paper")
        self.x = Snapshot(
            "SOXLUSDT", 0, 0, 0, 0, 300, 300, 50, 10, True, True, True, True, True, 1, D(".0008")
        )
        self.e = dict(
            symbol="SOXL-USDT",
            event_type="tape_order_submitted",
            position_side="SHORT",
            side="sell",
            quantity=0.11,
            limit_price=50,
            tape_order_id=13,
            active_after_ms=1,
            expire_at_ms=5,
            timestamp="t",
        )

    def tearDown(self):
        self.j.db.close()
        self.t.cleanup()

    def test_restart(self):
        p = self.j.stage(self.e, self.x, 1).params
        key = p["newClientOrderId"]
        self.j.db.close()
        self.j = Journal(self.path, "paper")
        self.assertEqual(self.j.due(2), [(key, "uncertain")])
        with self.assertRaises(ValueError):
            self.j.stage(dict(self.e, tape_order_id=14), self.x, 1)
        self.j.observe(key, "PARTIALLY_FILLED", 2)
        self.assertEqual(self.j.due(5), [(key, "PARTIALLY_FILLED")])
        self.j.observe(key, "CANCELED", 6)
        self.assertEqual(self.j.due(7), [])
        with self.assertRaises(ValueError):
            self.j.stage(self.e, self.x, 1)
        with self.assertRaises(ValueError):
            self.j.observe(key, "NEW", 7)

    def test_risk(self):
        for kw in [
            dict(position=1),
            dict(reserved_open_margin=200),
            dict(initial_margin=200),
            dict(available=0),
            dict(account_time_ms=0),
            dict(leverage=26),
            dict(isolated=False),
            dict(reconciled=False),
            dict(feed_ok=False),
            dict(nfi_cutover_confirmed=False),
            dict(one_way=False),
        ]:
            with self.assertRaises(ValueError):
                self.j.stage(self.e, replace(self.x, **kw), 1)

    def test_exit(self):
        x = replace(self.x, position=D("-.11"), available=0, feed_ok=False)
        e = dict(self.e, side="buy")
        with self.assertRaises(ValueError):
            self.j.stage(e, replace(x, reserved_close=0.01), 1)
        self.assertTrue(self.j.stage(e, x, 1).reducing)

    def test_limits(self):
        for kw in [
            dict(limit_price=48),
            dict(quantity=0.021),
            dict(quantity=0.01),
            dict(symbol="HYPE-USDT"),
            dict(active_after_ms=2),
            dict(expire_at_ms=1),
        ]:
            with self.assertRaises(ValueError):
                self.j.stage(dict(self.e, **kw), self.x, 1)

    def test_open_orders(self):
        k = self.j.stage(self.e, self.x, 1).params["newClientOrderId"]
        self.j.observe(k, "NEW", 1)
        e = dict(self.e, tape_order_id=22)
        with self.assertRaises(ValueError):
            self.j.stage(e, self.x, 1)
        y = replace(self.x, open_ids=frozenset([k]), reserved_open_margin=1)
        with self.assertRaises(ValueError):
            self.j.stage(dict(e, position_side="LONG", side="buy"), y, 1)
        self.assertFalse(self.j.stage(e, y, 1).reducing)

    def test_ordering(self):
        cancel = dict(self.e, tape_order_id=3, event_type="tape_order_cancelled", reason="strategy")
        self.assertEqual(cancel_first([self.e, cancel]), [cancel, self.e])
        with self.assertRaises(ValueError):
            cancel_first([self.e, dict(cancel, timestamp="u")])


if __name__ == "__main__":
    unittest.main()

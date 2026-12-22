from unittest import TestCase
from types import SimpleNamespace
from .stream609 import Stream, KEY
from .native609 import leverage, direct_size


class TestStream(TestCase):
    def test_leverage_is_native(self):
        self.assertEqual(leverage(0.01), 25)
        self.assertEqual(leverage(0.08), 10)
        state = dict(equity=100, available_cash=80)
        self.assertGreater(direct_size(state, 40, 14, 0.03), direct_size(state, 40, 2, 0.03))

    def test_exact_delta(self):
        s = Stream(1000)
        s.engine = SimpleNamespace(limits={"SHORT": 14})
        s.last = 2000
        x = {"positions": {KEY: {"SHORT": {"size": 0.11}}}}
        q = s.instruction(
            "SHORT", dict(target_quantity=0.23, limit_price=41, delay_ms=1000, ttl_ms=5000), x, 1
        )
        self.assertEqual((q["quantity"], q["side"], q["entry_leverage"]), ("0.12", "sell", 14))
        r = s.instruction(
            "SHORT", dict(target_quantity=0, limit_price=39, delay_ms=1000, ttl_ms=5000), x, 2
        )
        self.assertEqual((r["quantity"], r["side"], r["entry_leverage"]), ("0.11", "buy", None))

    def test_split_short_exit(self):
        from .native609 import together
        from .oneway_orders import translate
        from decimal import Decimal as D

        s = Stream(1000)
        s.last = 2000
        x = dict(positions={KEY: {"SHORT": {"size": 1}}}, pending_orders={}, pending_reductions={})
        a = dict(target_quantity=0.4, execution="passive", limit_price=40, ttl_ms=10000)
        group = together(a, [(40, 40), (0, 39)], 1)
        p, r = s.split_exit(group, x, 7)

        def check(e, held, booked):
            return translate(
                e,
                namespace="example",
                signed_position=D(held),
                outstanding_reductions=D(booked),
                mark=41,
                now_ms=3000,
            ).params

        first = check(p, "-1", "0")
        for held, booked in [("-1", ".6"), ("-.7", ".3"), ("-.4", "0")]:
            second = check(r, held, booked)
            self.assertEqual(
                (second["quantity"], second["side"], second["reduceOnly"]), ("0.4", "BUY", "true")
            )
            self.assertNotEqual(first["newClientOrderId"], second["newClientOrderId"])
        with self.assertRaises(ValueError):
            check(r, "-.69", ".3")
        with self.assertRaises(ValueError):
            s.split_exit(dict(group, resting_reduction=None), x, 7)
        x["pending_reductions"] = {KEY: {"SHORT": True}}
        with self.assertRaises(ValueError):
            s.split_exit(group, x, 7)

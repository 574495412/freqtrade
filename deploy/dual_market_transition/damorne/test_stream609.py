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

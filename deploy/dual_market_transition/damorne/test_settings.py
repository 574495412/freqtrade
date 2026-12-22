import unittest
from unittest.mock import Mock
from .settings import Settings, SYMBOL


class TestSettings(unittest.TestCase):
    def setUp(self):
        self.c = Settings(Mock(), {"key": "stub", "secret": "stub"}, guard=Mock(), writes=True)
        self.c.check_wallet = Mock()
        self.c.config = Mock(side_effect=[("CROSSED", 1), ("ISOLATED", 1)])
        self.c._guarded = Mock(side_effect=[[], [], [], {"code": 200}])

    def test_flat(self):
        self.assertEqual(self.c.prepare("test", lambda: True, isolate=True), ("ISOLATED", 1))
        self.assertEqual(
            self.c._guarded.call_args.args[:3],
            ("POST", "/fapi/v1/marginType", {"symbol": SYMBOL, "marginType": "ISOLATED"}),
        )

    def test_no_orders(self):
        with self.assertRaises(PermissionError):
            self.c.request("POST", "/fapi/v1/order", {})

    def test_block_exposure(self):
        for i in range(3):
            self.c.config = Mock(return_value=("CROSSED", 1))
            self.c._guarded = Mock(side_effect=[[]] * i + [[{"symbol": SYMBOL}]])
            with self.assertRaises(ValueError):
                self.c.prepare("test", lambda: True, isolate=True)
            self.assertFalse(any(c.args[0] == "POST" for c in self.c._guarded.call_args_list))

    def test_changed_worker(self):
        with self.assertRaises(ValueError):
            self.c.prepare("test", lambda: False, isolate=True)

    def test_dynamic(self):
        self.c.config = Mock(side_effect=[("ISOLATED", 1), ("ISOLATED", 18)])
        self.c._guarded = Mock(side_effect=[[], [], [], dict(symbol=SYMBOL, leverage=18)])
        self.assertEqual(self.c.prepare("test", lambda: True, leverage=18), ("ISOLATED", 18))
        with self.assertRaises(ValueError):
            self.c.prepare("test", lambda: True, leverage=26)

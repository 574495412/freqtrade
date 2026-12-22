import unittest
from unittest.mock import Mock
from types import SimpleNamespace
from decimal import Decimal as D
from .margin import SharedSlot


class SlotTest(unittest.TestCase):
    def setUp(self):
        self.l = Mock(environment="mainnet", account_scope="stub")
        self.s = SharedSlot(self.l, lambda: D(120), lambda: D(50), lambda: True, tuple)
        self.q = dict(
            symbol="SOXLUSDT",
            reduceOnly="false",
            side="BUY",
            quantity="1",
            price="41",
            newClientOrderId="dm686-test",
        )
        self.x = SimpleNamespace(
            isolated=True,
            nfi_cutover_confirmed=True,
            equity=100,
            initial_margin=0,
            reserved_open_margin=0,
            available=120,
            mark=40,
            leverage=10,
            fee_rate=".0008",
        )

    def test_protect(self):
        self.s.acquire(self.q, self.x, 200)
        args = self.l.reserve.call_args
        self.assertEqual(args.args[:4], ("dm686-test", "incumbent", "SOXLUSDT", D("5.1656")))
        self.assertEqual(args.kwargs, dict(minimum_unreserved=D(50)))
        self.assertEqual(args.args[4](), D(120))

    def test_block(self):
        with self.assertRaises(ValueError):
            self.s.acquire(self.q, self.x, 5)
        with self.assertRaises(ValueError):
            self.s.acquire(dict(self.q, symbol="HYPEUSDT"), self.x, 100)
        self.s.cutover = lambda: False
        with self.assertRaises(ValueError):
            self.s.acquire(self.q, self.x, 100)
        self.l.reserve.assert_not_called()

    def test_duplicate(self):
        self.l.reserve.return_value = False
        with self.assertRaises(ValueError):
            self.s.acquire(self.q, self.x, 100)

    def test_reserve_and_fee_headroom(self):
        from .executor import SPOT_RESERVED, FUTURES_CAP, BUFFER, BUDGET

        self.assertEqual((SPOT_RESERVED, FUTURES_CAP, BUFFER, BUDGET), (100, 99, 1, 200))
        self.x.initial_margin = D("94")
        with self.assertRaises(ValueError):
            self.s.acquire(self.q, self.x, 200)
        self.l.reserve.assert_not_called()

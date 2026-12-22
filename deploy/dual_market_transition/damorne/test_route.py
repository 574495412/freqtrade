from unittest.mock import Mock
from unittest import TestCase
from .route609 import Route
from .executor import SYMBOL


class TestRoute(TestCase):
    def setUp(self):
        self.ex = Mock()
        self.ex.venue.scope = "key"
        self.ex.slot.ledger.account_scope = "wallet"
        self.ex.clock.return_value = 3000
        self.ex.position.return_value = 0
        self.client = Mock(scope="key")
        self.client.config.return_value = ("ISOLATED", 1)
        self.client.prepare.return_value = ("ISOLATED", 14)
        self.x = Mock(symbol=SYMBOL, isolated=True, leverage=14)
        self.r = Route(self.ex, self.client, "wallet", lambda: True, lambda: (self.x, 100, 100))
        self.e = dict(
            symbol="SOXL-USDT",
            position_side="SHORT",
            side="sell",
            event_type="tape_order_submitted",
            active_after_ms=2000,
            expire_at_ms=4000,
            entry_leverage=14,
        )

    def test_native_leverage(self):
        self.r.dispatch(self.e)
        self.assertEqual(self.client.prepare.call_args.kwargs["leverage"], 14)
        self.ex.submit.assert_called_once_with(self.e, self.x, leo_free=100, remaining_budget=100)

    def test_unchanged_position(self):
        self.ex.position.return_value = -1
        with self.assertRaises(ValueError):
            self.r.dispatch(self.e)
        self.client.prepare.assert_not_called()
        self.ex.submit.assert_not_called()

    def test_expiry(self):
        self.ex.clock.side_effect = [3000, 4001]
        with self.assertRaises(ValueError):
            self.r.dispatch(self.e)
        self.ex.submit.assert_not_called()

    def test_stale(self):
        self.x.leverage = 1
        with self.assertRaises(ValueError):
            self.r.dispatch(self.e)
        self.ex.submit.assert_not_called()

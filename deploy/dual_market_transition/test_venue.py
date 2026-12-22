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

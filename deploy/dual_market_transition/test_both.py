import unittest, tempfile, sqlite3
from pathlib import Path
from deploy.dual_market_transition.inspect_both import snapshot, inventory, pid
from unittest.mock import patch
from contextlib import closing


class TestCheck(unittest.TestCase):
    def test_snapshot(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "trades.sqlite"
            with self.assertRaises(sqlite3.OperationalError):
                snapshot(p)
            self.assertFalse(p.exists())
            with closing(sqlite3.connect(p)) as con:
                con.executescript("""CREATE TABLE trades(strategy,pair,is_short,is_open);
                INSERT INTO trades VALUES ('NFI','X',0,1),('NFI','Y',1,0);
                CREATE TABLE orders(ft_is_open);
                INSERT INTO orders VALUES(1),(0),(1);""")
            old = p.read_bytes()
            self.assertEqual(snapshot(p), dict(open_trades=[("NFI", "X", 0, 1)], open_orders=2))
            self.assertEqual(old, p.read_bytes())

    def test_separate(self):
        with patch(
            "deploy.dual_market_transition.inspect_both.report",
            side_effect=[RuntimeError(), dict(pid=3, venue_reconciled=False)],
        ) as get:
            data = inventory()
            self.assertEqual([c.args[0] for c in get.call_args_list], ["spot", "futures"])
            self.assertEqual(data["release"], "HOLD")
            self.assertIn("error", data["markets"]["spot"])
            self.assertEqual(data["markets"]["futures"]["pid"], 3)
        self.assertRaises(ValueError, pid, "other")

    def test_market_services(self):
        with patch(
            "deploy.dual_market_transition.inspect_both.subprocess.check_output", return_value=b"23"
        ) as get:
            for market in ("spot", "futures"):
                self.assertEqual(pid(market), 23)
                self.assertEqual(get.call_args.args[0][2], f"freqtrade-live-{market}.service")

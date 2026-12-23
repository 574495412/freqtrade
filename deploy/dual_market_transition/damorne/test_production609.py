import tempfile
from unittest import TestCase
from unittest.mock import Mock, patch
from decimal import Decimal as D
from pathlib import Path
from .production609 import Funding, retired, session
from .executor import Executor, SYMBOL, request_weight


class TestProduction(TestCase):
    def test_reject_nonprivate_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp).chmod(0o755)
            with self.assertRaises(PermissionError), session(tmp, Mock()):
                self.fail()

    @patch(__package__ + ".production609.paused", return_value=True)
    @patch(__package__ + ".production609.report")
    @patch(__package__ + ".production609.unit_pid", return_value=0)
    @patch(__package__ + ".production609.snapshot")
    def test_retired(self, snapshot, pid, report, paused):
        pids = dict(spot=1, futures=2)
        s = dict(pid=1, open_orders=0, open_trades=[("NFI", "UNI/USDT", False, 1)])
        f = dict(pid=2, open_orders=0, open_trades=[])
        snapshot.return_value = s
        report.return_value = f
        self.assertTrue(retired(pids))
        f["open_orders"] = 1
        self.assertFalse(retired(pids))
        f["open_orders"] = 0
        s["open_orders"] = 1
        self.assertFalse(retired(pids))
        s["open_orders"] = 0
        pid.return_value = 3
        self.assertFalse(retired(pids))

    @patch(__package__ + ".production609.millis")
    def test_funding(self, clock):
        f = Executor(Mock(scope="test"), ":memory:")
        db = f.book.db
        self.addCleanup(db.close)
        clock.return_value = 60000
        funding = Funding(f)
        self.assertEqual(funding(), 0)
        f.venue.request.assert_not_called()
        db.execute("INSERT INTO intents VALUES ('x','{}',9000,'FILLED',1000)")
        db.execute("UPDATE intents SET observed=5000")
        self.assertEqual(db.execute("SELECT t FROM funding_origin").fetchone(), (1000,))
        record = dict(
            symbol=SYMBOL,
            asset="USDT",
            incomeType="FUNDING_FEE",
            time=2000,
            tranId=7,
            income="-0.12",
        )
        f.venue.request.return_value = [record]
        for now in (120000, 120100, 180000):
            clock.return_value = now
            self.assertEqual(funding(), D("-.12"))
        self.assertEqual(f.venue.request.call_count, 2)
        self.assertEqual(request_weight("GET", "/fapi/v1/income", {}), 30)
        for i, rows in enumerate(
            [[], [dict(record, symbol="HYPEUSDT")], [dict(record, income="1")], [record, record]]
        ):
            clock.return_value = 240000 + i * 60000
            f.venue.request.return_value = rows
            with self.assertRaises(ValueError):
                funding()

    @patch("requests.get")
    def test_guarded_quotes(self, get):
        from .production609 import quote, PAIR

        guard = Mock()
        get.return_value.status_code = 200
        for url, symbol, weight in [
            ("https://api.binance.com/api/v3/ticker/bookTicker", PAIR, 2),
            ("https://fapi.binance.com/fapi/v1/premiumIndex", SYMBOL, 1),
        ]:
            quote(url, symbol, guard)
            guard.acquire.assert_called_with(weight, max_wait=2)
        get.return_value.status_code = 429
        with self.assertRaises(ValueError):
            quote(url, symbol, guard)
        self.assertEqual(guard.release.call_count, 3)
        self.assertEqual(guard.response.call_count, 3)
        with self.assertRaises(KeyError):
            quote(url, "HYPEUSDT", guard)
        self.assertEqual(request_weight("GET", "/api/v3/openOrders", dict(symbol=PAIR)), 6)
        self.assertEqual(request_weight("GET", "/api/v3/openOrders", {}), 80)
        self.assertEqual(request_weight("GET", "/fapi/v1/order", dict(symbol=SYMBOL)), 1)

    def test_resample_only_verified_stale_balance(self):
        from .binding import Binding

        b = object.__new__(Binding)
        b.sample = Mock(side_effect=[None, D(0)])
        self.assertEqual(b.available(), 0)
        b.sample = Mock(side_effect=[None, None])
        with self.assertRaisesRegex(ValueError, "stale"):
            b.available()
        b.sample = Mock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):
            b.available()
        b.sample.assert_called_once()

from unittest import TestCase
from unittest.mock import Mock, patch
from .market609 import cash, calendar, wait_seconds
from .observer import tape


class MarketTest(TestCase):
    def test_windows(self):
        self.assertEqual(calendar("XNYS").schedule.loc["2026-12-22"].open.hour, 14)
        with self.assertRaises(ValueError):
            wait_seconds(1, 5, 1501)

    def test_tape_cost(self):
        s, guard = Mock(), Mock()
        s.get.return_value.status_code = 429
        with self.assertRaises(ValueError):
            tape(s, guard)
        self.assertEqual(guard.acquire.call_args.args, (5,))
        guard.release.assert_called_once()
        guard.response.assert_called_once()

    @patch(__package__ + ".market609.get")
    def test_reference(self, get):
        end = 1797941460000
        r = get.return_value
        r.headers = {"x-mbx-used-weight-1m": "50"}
        r.json.return_value = [
            [i, 1, 1, 1, 1, 1, i + 59999, 1] for i in range(end - 400 * 60000, end, 60000)
        ]
        frames = cash(end)
        self.assertEqual(len(frames), 11)
        self.assertNotIn("MPWR", frames)
        urls = {c.kwargs["params"]["symbol"]: c.args[0] for c in get.call_args_list}
        for symbol in ("SOXLBUSDT", "SOXSBUSDT"):
            self.assertEqual(urls[symbol], "https://api.binance.com/api/v3/klines")
        self.assertEqual(urls["AMDUSDT"], "https://fapi.binance.com/fapi/v1/klines")

    def test_pretransport_cooldown(self):
        from .observer import read_page

        class Cooldown(Exception):
            pass

        s, guard, done = Mock(), Mock(), Mock()
        done.is_set.return_value = False
        done.wait.return_value = False
        guard.cooldown_error = Cooldown
        guard.acquire.side_effect = [Cooldown(), 1]
        s.get.return_value.status_code = 200
        self.assertIs(read_page(s, guard, done), s.get.return_value)
        self.assertEqual(guard.acquire.call_count, 2)
        s.get.assert_called_once()
        guard.release.assert_called_once_with(1)

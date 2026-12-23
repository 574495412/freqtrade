from unittest import TestCase
from unittest.mock import patch
from .market609 import cash, PreparedCash
from .push609 import SYMBOLS, ReferenceCloses, aggregate
import pandas as pd

END = 1797941460000


def event(pair):
    k = dict(s=pair, t=END, T=END + 59999, x=True, i="1m", o="1", h="2", l="1", c="2", v="4", q="7")
    return dict(stream=pair.lower() + "@kline_1m", data=dict(e="kline", s=pair, E=END + 60000, k=k))


class PushTest(TestCase):
    def test_trade_hint(self):
        data = dict(e="aggTrade", s="SOXLUSDT", E=104, T=100, f=10, l=29)
        msg = dict(stream="soxlusdt@aggTrade", data=data)
        self.assertEqual(aggregate(msg, 105), (29, 100))
        for change in (dict(f=30), dict(E=106), dict(T=105), dict(s="HYPEUSDT")):
            with self.assertRaises(ValueError):
                aggregate(dict(msg, data=dict(data, **change)), 105)

    @patch(__package__ + ".market609.get")
    def test_rolling_matches_rest_and_only_missing_fetches(self, get):
        def page(end):
            return [
                [t, "1", "2", "1", "2", "4", t + 59999, "7"]
                for t in range(end - 400 * 60000, end, 60000)
            ]

        reply = get.return_value
        reply.headers = {"x-mbx-used-weight-1m": "1"}
        reply.json.return_value = page(END)
        prior = PreparedCash(cash(END), END + 60000)
        reply.json.return_value = page(END + 60000)
        full = PreparedCash(cash(END + 60000), END + 120000)
        refs = ReferenceCloses()
        for pair in SYMBOLS:
            refs.add(event(pair), END + 61000, spot=pair.endswith("BUSDT"))
        pushed = refs.advance(prior, END + 60000)
        get.reset_mock()
        rolled = PreparedCash(cash(END + 60000, pushed=pushed), END + 120000)
        get.assert_not_called()
        for a, b in zip(full.features[1:], rolled.features[1:]):
            pd.testing.assert_frame_equal(a, b)
        del pushed["SOXL"]
        cash(END + 60000, pushed=pushed)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.kwargs["params"]["symbol"], "SOXLBUSDT")
        self.assertEqual(refs.advance(prior, END + 120000), {})

    def test_ignore_open_and_reject_conflicts(self):
        refs = ReferenceCloses()
        msg = event("AMDUSDT")
        msg["data"]["k"]["x"] = False
        refs.add(msg, END + 60000, spot=False)
        self.assertFalse(refs.rows)
        msg["data"]["k"]["x"] = True
        with self.assertRaises(ValueError):
            refs.add(msg, END + 59999, spot=False)
        refs.add(msg, END + 61000, spot=False)
        msg["data"]["k"]["c"] = "1"
        with self.assertRaises(ValueError):
            refs.add(msg, END + 61000, spot=False)

    @patch(__package__ + ".observer.prefetch_soxl")
    def test_bounded_reconnect_history(self, load):
        from .observer import HistoryPrefix

        history = HistoryPrefix()
        load.side_effect = [[1], [2], [3]]
        self.assertEqual(history.get(END, None), [1])
        self.assertEqual(history.get(END + 60000, None), [1])
        self.assertEqual(history.get(END + 61 * 60000, None), [2])
        self.assertEqual(history.get(END, None), [3])
        self.assertEqual(load.call_count, 3)

    def test_only_cached_holes_can_be_removed(self):
        from .observer import verified_suffix, check_page

        tape = {i: (dict(id=i), 1234) for i in range(10, 20)}
        rows = [dict(id=i) for i in range(10, 24) if i != 16]
        suffix = verified_suffix(rows, 20, tape)
        self.assertEqual(suffix, rows[-4:])
        check_page(suffix, 20)
        for bad in (rows[:-2] + rows[-1:], rows[:9] + rows[10:], [dict(id=10, qty="1")] + rows[1:]):
            with self.assertRaises(ValueError):
                check_page(verified_suffix(bad, 20, tape), 20)
        del tape[16]
        self.assertIs(verified_suffix(rows, 20, tape), rows)

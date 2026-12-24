"""Finalized exchange minute and causal raw-tape watermark regressions."""

from unittest import TestCase
from .market609 import Minute, Prints, SYMS
from .observer import PageBudget, boundary_urgent, need_page

START = 1798109940000
END = START + 60000
IDS = list(range(556519653, 556519660))


def closed_minute():
    m = Minute(START)
    for sec in range(60):
        t = START + sec * 1000
        m.add(dict(stream="soxlusdt@markPrice@1s", data=dict(
            e="markPriceUpdate", s="SOXLUSDT", E=t, p="40"
        )), t + 20)
    for sym in SYMS:
        pair = sym + "USDT"
        k = dict(s=pair, t=START, T=END - 1, x=True, i="1m",
                 o="40", h="41", l="40", c="41", v="7", q="283",
                 n=7, V="7", Q="283", f=IDS[0], L=IDS[-1])
        m.add(dict(stream=pair.lower() + "@kline_1m",
                   data=dict(e="kline", s=pair, E=END, k=k)), END + 400)
    return m


def raw():
    return [dict(id=i, time=END - 7000 + n * 1000, price="40" if n < 4 else "41",
                 qty="1", isBuyerMaker=False) for n, i in enumerate(IDS)]


def add(tape, rows, received):
    tape.add(dict(status=200, send=received - 20, received=received, data=rows), received)


class BoundaryTest(TestCase):
    def test_exact_exchange_close_proves_boundary_without_future_print(self):
        m, tape = closed_minute(), Prints()
        add(tape, raw()[:-1], END - 1)
        self.assertFalse(tape.ready(m, END, END + 4200))
        # Last raw ID belongs before boundary, received after it; retain its
        # exchange time, not the receipt-hour/minute. No missing raw fabricated.
        add(tape, raw()[-1:], END + 400)
        self.assertTrue(tape.ready(m, END, END + 401))
        self.assertFalse(tape.ready(m, END + 5000, END + 9200))
        add(tape, raw()[-1:], END + 900)
        self.assertEqual(len(tape.data), 7)
        self.assertTrue(tape.ready(m, END, END + 4200))

    def test_late_missing_conflicting_and_bad_minute_fail_closed(self):
        for mode in ("late", "missing", "volume", "bad_mark", "extra", "extra_before", "wrong_count", "stale", "conflict"):
            with self.subTest(mode=mode):
                m, tape, rows = closed_minute(), Prints(), raw()
                seen = END + 400
                if mode == "late":
                    seen = END + 4200
                elif mode == "missing":
                    del rows[3]
                elif mode == "volume":
                    rows[-1]["qty"] = "2"
                elif mode == "bad_mark":
                    del m.marks[59]
                elif mode == "extra":
                    rows.append(dict(rows[-1], id=IDS[-1]+1, time=END-1))
                elif mode == "extra_before":
                    rows.insert(0, dict(rows[0], id=IDS[0]-1, time=END-8000))
                elif mode == "wrong_count":
                    bar, first, last = m.bars["SOXL"]
                    m.bars["SOXL"] = (bar[:8] + (8,) + bar[9:], first, last)
                elif mode == "stale":
                    for row in rows:
                        row["time"] -= 11000
                add(tape, rows, seen)
                if mode == "conflict":
                    add(tape, [dict(rows[-1], qty="2")], seen + 1)
                self.assertFalse(tape.ready(m, END, END + 4200))

    def test_intraminute_requires_post_tick_raw_and_contiguous_prefix(self):
        m, tape = closed_minute(), Prints()
        add(tape, raw(), END + 400)
        add(tape, [dict(raw()[-1], id=IDS[-1]+1, time=END+300)], END+500)
        self.assertFalse(tape.ready(m, END+5000, END+9200))
        add(tape, [dict(raw()[-1], id=IDS[-1]+3, time=END+5010)], END+5100)
        self.assertFalse(tape.ready(m, END+5000, END+9200))
        add(tape, [dict(raw()[-1], id=IDS[-1]+2, time=END+2500)], END+5200)
        self.assertTrue(tape.ready(m, END+5000, END+9200))
        self.assertFalse(tape.ready(m, END+5000, END+5150))

    def test_urgent_boundary_bursts_keep_original_limits(self):
        self.assertTrue(need_page(START, END+200, END-1, 10, 12, END+1))
        self.assertTrue(boundary_urgent(START, END+200, END-1, 10, 12, END+1))
        for args in (
            (START, END+200, END-1, 10, 10, END+1),
            (START, END+200, END-1, 10, 12, END-1),
            (START, END+4200, END-1, 10, 12, END+1),
            (START, END+200, END+1, 10, 12, END+1),
        ):
            self.assertFalse(boundary_urgent(*args))
        b = PageBudget()
        self.assertTrue(b.admit(0, 2))
        self.assertFalse(b.admit(500, 2))
        self.assertTrue(b.admit(500, 2, boundary=True))
        self.assertTrue(b.admit(1000, 2, boundary=True))
        self.assertTrue(b.admit(1500, 2, boundary=True))
        self.assertFalse(b.admit(2000, 2, boundary=True))
        b = PageBudget()
        times = [t for t in range(0,180000,40) if b.admit(t,2,boundary=True)]
        self.assertTrue(all(t-p >= 60000 for p,t in zip(times,times[50:])))
        self.assertTrue(all(t-p >= 500 for p,t in zip(times,times[1:])))

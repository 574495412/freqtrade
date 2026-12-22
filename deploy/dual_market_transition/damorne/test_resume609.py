from types import SimpleNamespace as S
from decimal import Decimal
from unittest import TestCase
from .resume609 import capture, load, restore
from .wait_paused import ready


class Restart(TestCase):
    def test_warm(self):
        env = [
            b"FREQTRADE__INITIAL_STATE=paused",
            b'FREQTRADE__EXCHANGE__PAIR_WHITELIST=["UNI/USDT"]',
            b'FREQTRADE__PAIRLISTS=[{"method":"StaticPairList"}]',
        ]
        info = dict(pid=23, pairs=1, process_start_ticks=4, time=100)
        self.assertTrue(ready(23, info, 4, 110, env))
        for p, t, now, e in [
            (24, 4, 110, env),
            (23, 5, 110, env),
            (23, 4, 130, env),
            (23, 4, 110, env[1:]),
        ]:
            self.assertFalse(ready(p, info, t, now, e))

    def test_resume(self):
        long = S(distance={True: 1.1}, deadline=987, prices={1: 9})
        short = S(book=long, extra=S(mechanism="split"), slices=[(2, 32)], cost=Decimal("1.234"))
        engine = S(books={"SHORT": short, "LONG": long}, limits={"LONG": 14})
        row = capture(engine, ("id", {}, Decimal(1), Decimal(0)), 333, 60)
        saved = load(row, 333, 60)
        long.deadline = 9
        long.prices = {2: 8}
        short.extra = None
        stream = S(engine=engine)
        restore(stream, saved, 333)
        self.assertEqual(
            (long.deadline, long.prices, short.extra.mechanism), (987, {2: 8}, "split")
        )
        self.assertIs(short.book, long)
        with self.assertRaises(ValueError):
            load(row, 333, 61)

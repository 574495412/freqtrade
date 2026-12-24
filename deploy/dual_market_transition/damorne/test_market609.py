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

    def test_queue_exception_releases(self):
        from .quota609 import Queue

        q = Queue()
        with self.assertRaises(ValueError), q.slot(True):
            raise ValueError()
        self.assertFalse(q.busy)
        self.assertEqual(q.urgent, 0)

    def test_tape_precedes_background(self):
        from .quota609 import Queue
        from concurrent.futures import ThreadPoolExecutor
        import time

        q = Queue()
        order = []

        def submit(urgent):
            with q.slot(urgent):
                order.append(urgent)

        with ThreadPoolExecutor(2) as pool:
            with q.slot():
                a = pool.submit(submit, False)
                b = pool.submit(submit, True)
                until = time.monotonic() + 2
                while not q.urgent and time.monotonic() < until:
                    time.sleep(0.001)
                self.assertEqual(q.urgent, 1)
            a.result()
            b.result()
        self.assertEqual(order, [True, False])

    def test_slow_tape_budget(self):
        from .observer import need_page

        last = 0
        calls = []
        for t in range(100, 120000, 100):
            if need_page(0, t, last, last // 100, t // 100, t):
                calls.append(t)
                last = t
        self.assertEqual(len(calls), 14)
        self.assertEqual(calls[:2], [20000, 40000])
        self.assertEqual(calls[-2:], [110200, 115200])

    def test_mid_window_push_only(self):
        from .observer import need_page

        self.assertFalse(need_page(0, 62500, 60200, 10, 10))
        self.assertFalse(need_page(0, 62500, 60200, 10, 11))
        self.assertFalse(need_page(0, 62600, 62500, 11, 12))
        self.assertFalse(need_page(0, 63500, 60200, 10, 11))
        self.assertTrue(need_page(0, 65150, 62500, 11, 12, 65001))

    def test_flat_cadence_keeps_raw_overlap_guard(self):
        from types import SimpleNamespace
        from .observer import flat_cadence, need_page, skip_flat_clock

        self.assertFalse(flat_cadence(None, 65000))
        self.assertFalse(flat_cadence(SimpleNamespace(flat_until_ms=True), 65000))
        lease = SimpleNamespace(flat_until_ms=80000)
        self.assertTrue(flat_cadence(lease, 65000))
        self.assertFalse(flat_cadence(lease, 75000))
        def skip(consumer=lease, tick=65000, clock=65001, joined=True, minute_bad=False, tape_bad=False):
            return skip_flat_clock(consumer, tick, clock, joined=joined, minute_bad=minute_bad, tape_bad=tape_bad)
        self.assertTrue(skip())
        self.assertFalse(skip(consumer=None))
        self.assertFalse(skip(tick=70000))
        self.assertFalse(skip(clock=75001))
        self.assertFalse(skip(joined=False))
        self.assertFalse(skip(minute_bad=True))
        self.assertFalse(skip(tape_bad=True))
        self.assertTrue(need_page(0, 65200, 62500, 11, 12, 65000))
        self.assertFalse(need_page(0, 65200, 62500, 11, 12, 65000, period=10000))
        self.assertTrue(need_page(0, 65200, 62500, 11, 211, 65000, period=10000))
        self.assertTrue(need_page(0, 70200, 62500, 11, 12, 70000, period=10000))

        # With one print every second and WS hints, the periodic polls fall
        # from 12 to 6 per minute; high-ID push backpressure is unchanged.
        def pages(period):
            last = 0
            calls = []
            for t in range(60000, 120000, 50):
                if need_page(0, t, last, last // 1000, t // 1000, t, period=period):
                    calls.append(t)
                    last = t
            return len(calls)
        self.assertEqual((pages(5000), pages(10000)), (12, 6))

    def test_burst_budget_and_recovery(self):
        from .observer import PageBudget, check_page

        b = PageBudget()
        self.assertTrue(b.admit(0, 500))
        self.assertFalse(b.admit(499, 750))
        self.assertFalse(b.admit(500, 200))
        self.assertTrue(b.admit(500, 550))
        self.assertTrue(b.admit(1000, 550))
        self.assertTrue(b.admit(1500, 550))
        self.assertFalse(b.admit(2000, 550))
        check_page([{"id": i} for i in range(551, 1551)], 1001)
        for page in ([], [{"id": 1101}], [{"id": 1001}, {"id": 1003}]):
            with self.assertRaises(ValueError):
                check_page(page, 1001)

    def test_rolling_limit_including_minute_transition(self):
        from .observer import PageBudget

        b = PageBudget()
        times = [t for t in range(59000, 239000, 40) if b.admit(t, 1000)]
        self.assertGreaterEqual(len(times), 145)
        self.assertTrue(all(t - p >= 60000 for t, p in zip(times[50:], times)))
        self.assertTrue(all(t - p >= 500 for t, p in zip(times[1:], times)))

    def test_burst_overlap(self):
        from .observer import need_page

        # 200 IDs at the early page, another 850 before the next poll.
        last_id = 0
        for t, high in [(1500, 200), (3100, 1050)]:
            if need_page(0, t, 0, last_id, high):
                self.assertLessEqual(high - last_id, 1000)
                last_id = high
        self.assertEqual(last_id, 1050)
        self.assertFalse(need_page(0, 2000, 1000, 0, 199))

    def test_boundary_evidence(self):
        from .observer import need_page

        self.assertFalse(need_page(0, 65200, 64999, 90, 91))
        self.assertTrue(need_page(0, 65850, 64999, 90, 91))
        self.assertTrue(need_page(0, 65200, 64999, 90, 91, 65000))
        self.assertFalse(need_page(0, 65200, 65000, 90, 91))
        self.assertTrue(need_page(0, 65200, 65000, 90, 590))

    def test_pause_until_reset(self):
        from .observer import quota_wait
        from types import SimpleNamespace

        g = SimpleNamespace(weight_rate=15)
        self.assertEqual(quota_wait(89000, 669, g), 0)
        self.assertEqual(quota_wait(89000, 670, g), 31.15)
        self.assertEqual(quota_wait(119900, 675, g), 0.25)

    def test_reference_warmup(self):
        from .market609 import PreparedCash, reference_features, cash
        import pandas as pd

        end = 1797941460000
        with patch(__package__ + ".market609.get") as get:
            r = get.return_value
            r.headers = {"x-mbx-used-weight-1m": "50"}
            r.json.return_value = [
                [i, 1, 1, 1, 1, 1, i + 59999, 1] for i in range(end - 400 * 60000, end, 60000)
            ]
            rows = cash(end)
            prepared = PreparedCash(rows, end + 60000)
        expected = reference_features(rows, end + 60000)
        for a, b in zip(prepared.features[1:], expected[1:]):
            pd.testing.assert_frame_equal(a, b)
        for k, v in expected[0].items():
            pd.testing.assert_series_equal(prepared.features[0][k], v)

    def test_quote_state_crosses_rolling_window(self):
        from .market609 import mirrors
        import pandas as pd

        state = pd.DataFrame(dict(active=[True], day=[1], vwap=[1]), index=[0])
        bids = pd.DataFrame(dict(t=[0, 10000, 20000, 30000, 40000], px=[100, 101, 101, 101, 101]))
        tape = pd.DataFrame(dict(time=[21000], price=[99], qty=[2], isBuyerMaker=[True]))
        mem = {}
        mirrors(tape.iloc[:0], bids.iloc[:3], state, mem)
        a, b = mirrors(tape, bids, state, mem)
        self.assertEqual(b.values.tolist(), [[30000, 1]])
        self.assertEqual(a.t.tolist(), [20000, 30000])
        c, d = mirrors(tape, bids, state, mem)
        pd.testing.assert_frame_equal(a, c)
        pd.testing.assert_frame_equal(b, d)
        with self.assertRaisesRegex(ValueError, "lost live quote"):
            mirrors(tape, bids.iloc[-1:], state, mem)


class DelayedClose(TestCase):
    def test_publication_lag(self):
        from threading import Lock
        from . import observer
        from .market609 import Minute

        for weight, status, second, expected in [
            (100, 200, 60000, "ok"),
            (675, 200, 60000, "hold"),
            (100, 429, 60000, "error"),
            (100, 200, 120000, "error"),
        ]:
            minute = Minute(0)
            done = Mock()
            done.wait.return_value = done.is_set.return_value = False
            row = [0, "1", "2", "1", "2", "3", 59999, "5", 1, "1", "2"]
            reply = Mock(status_code=status, headers={"x-mbx-used-weight-1m": str(weight)})
            reply.json.side_effect = [[row], [row, [second]]]
            with (
                patch.object(observer, "public_session") as session,
                patch.object(observer, "SYMS", ["SOXL", "NVDA"]),
                patch.object(observer, "now", return_value=62500),
            ):
                get = session.return_value.__enter__.return_value.get
                get.return_value = reply
                if expected == "error":
                    with self.assertRaises(ValueError):
                        observer.recover_closes(minute, Lock(), done)
                else:
                    observer.recover_closes(minute, Lock(), done)
                self.assertEqual("NVDA" in minute.bars, expected == "ok")
                self.assertNotIn("SOXL", minute.bars)
                self.assertEqual(get.call_count, 1 if status == 429 or weight >= 675 else 2)

    def test_reference_slots(self):
        from .market609 import reference_delay

        for t in range(10000):
            wait = round(reference_delay(t) * 1000)
            self.assertTrue(0 <= wait <= 2500)
            self.assertTrue(1200 <= (t + wait) % 5000 < 3700)
        stop, client = Mock(), Mock()
        stop.wait.return_value = True
        with patch(__package__ + ".market609.now", return_value=15000):
            with self.assertRaises(InterruptedError):
                cash(60000, client=client, stop=stop)
        client.get.assert_not_called()


class HistoryTest(TestCase):
    @patch(__package__ + ".market609.session")
    def test_prefetch_matches_full_window(self, session):
        from .market609 import future, prefetch_soxl, MIN

        def page(url, params, **kwargs):
            start = params["startTime"]
            end = min(params["endTime"] + 1, start + params["limit"] * MIN)
            reply = Mock()
            reply.json.return_value = [[t, params["symbol"]] for t in range(start, end, MIN)]
            return reply

        client = session.return_value.__enter__.return_value
        client.get.side_effect = page
        end = 10000 * MIN
        prefix = prefetch_soxl(end, None)
        self.assertEqual(client.get.call_count, 8)
        for drift in (0, MIN, 2 * MIN):
            client.get.reset_mock()
            split = future(end + drift, prefix)
            self.assertEqual(client.get.call_count, 6)
            full = future(end + drift)
            self.assertEqual(client.get.call_count, 20)
            for key in full:
                self.assertEqual(split[key]["bars"], full[key]["bars"])
        with self.assertRaises(ValueError):
            future(end, prefix[:10] + prefix[11:])

    @patch(__package__ + ".market609.session")
    def test_stopped_history_never_requests(self, session):
        from threading import Event
        from .market609 import prefetch_soxl

        stop = Event()
        stop.set()
        with self.assertRaises(InterruptedError):
            prefetch_soxl(1797950340000, stop)
        session.return_value.__enter__.return_value.get.assert_not_called()

    def test_warmup_propagates_gap_before_first_tick(self):
        from concurrent.futures import Future
        from .observer import now, wait_for_tick

        failed = Future()
        failed.set_exception(ValueError("raw trade gap"))
        stop = Mock()
        stop.is_set.side_effect = [False, False, True]
        with self.assertRaisesRegex(ValueError, "raw trade gap"):
            wait_for_tick(now() + 60000, [failed], stop)
        stop.wait.assert_not_called()
        self.assertTrue(wait_for_tick(now(), [], stop))
        self.assertFalse(wait_for_tick(now(), [], stop))


class PageAdmissionTest(TestCase):
    def test_only_full_overlap_can_resume(self):
        from .observer import PageAdmission

        gate = PageAdmission()
        broken = [dict(id=9), dict(id=11)]
        self.assertFalse(gate.accept(broken, 10))
        with self.assertRaisesRegex(ValueError, "raw trade gap"):
            gate.accept([dict(id=11)], 10)
        self.assertFalse(gate.accept(broken, 10))
        self.assertTrue(gate.accept([dict(id=9), dict(id=10), dict(id=11)], 10))
        self.assertEqual(gate.dropped, 0)

    def test_bounded_discard(self):
        from .observer import PageAdmission, DiscontinuousPage

        gate = PageAdmission()
        broken = [dict(id=9), dict(id=9)]
        for _ in range(2):
            self.assertFalse(gate.accept(broken, None))
        with self.assertRaises(DiscontinuousPage):
            gate.accept(broken, None)
        with self.assertRaisesRegex(ValueError, "invalid page size"):
            gate.accept([], None)

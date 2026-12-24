"""Read-only Binance reference projection. No trading transport attached."""

import threading, sys, json
from pathlib import Path
import requests
from .quota609 import public
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
import pandas as pd
from websockets.sync.client import connect
from websockets.exceptions import ConnectionClosed
from .stream609 import Stream, KEY
from .market609 import (
    PreparedCash,
    SYMS,
    Minute,
    Prints,
    frames,
    cash,
    future,
    prefetch_soxl,
    now,
    wait_seconds,
    session as public_session,
)

from .push609 import FUTURES_URL as URL, SPOT_URL, ReferenceCloses, aggregate


def tape(s, guard):
    with public.slot(urgent=True):
        return _tape(s, guard)


def _tape(s, guard):
    ticket = guard.acquire(5, max_wait=4) if guard is not None else None
    try:
        if guard is not None:
            guard.before_transport()
        r = s.get(
            "https://fapi.binance.com/fapi/v1/trades",
            params=dict(symbol="SOXLUSDT", limit=1000),
            timeout=4,
            allow_redirects=False,
        )
        if guard is not None:
            guard.response(r.status_code, r.headers, r.text)
        if r.status_code != 200:
            raise ValueError("trade feed unavailable")
        return r
    finally:
        if guard is not None:
            guard.release(ticket)


def read_page(s, guard, done):
    # Only retry quota admission. No retry on an exchange error or an uncertain response.
    if guard is None:
        return tape(s, None)
    for attempt in range(3):
        if done.is_set():
            return None
        try:
            return tape(s, guard)
        except guard.cooldown_error:
            print("DEFERRED", attempt + 1, flush=True)
            if done.wait(1 + attempt):
                return None
    raise ValueError("no public tape budget")


def quota_wait(at, weight, guard):
    if guard is None or weight + 5 < guard.weight_rate * 60 * 0.75:
        return 0
    # Preserve the admitted page and stop polling until the exchange minute resets.
    # Prints.ready still requires every ID, volume and a post-boundary observation.
    return (60150 - at % 60000) / 1000


def flat_cadence(consumer, clock):
    # Only the account owner can publish a finite verified-flat lease. Audits,
    # startup uncertainty, stale snapshots and exposure retain the 5s cadence.
    until = getattr(consumer, "flat_until_ms", 0)
    return type(until) is int and clock + 5000 < until


def skip_flat_clock(consumer, tick, clock, *, joined, minute_bad, tape_bad):
    return (
        joined and not minute_bad and not tape_bad and tick % 10000 == 5000
        and flat_cadence(consumer, max(tick, clock))
    )


def need_page(first, clock, last_time, last_id, high_id, notified=0, *, period=5000):
    # Push drives overlap protection even during warmup. No timer polling
    # between boundaries on a quiet tape. A late WS gets a bounded REST fallback.
    if clock < first:
        return False
    if high_id - last_id >= 200:
        return True
    if period not in (5000, 10000):
        raise ValueError("invalid observation period")
    boundary = clock // period * period
    if boundary < first + 60000 or last_time >= boundary:
        return False
    return clock - boundary >= (150 if notified >= boundary else 850)


def boundary_urgent(first, clock, last_time, last_id, high_id, notified):
    """Spend existing burst credit only on a confirmed outstanding boundary."""
    boundary = clock // 5000 * 5000
    return (
        boundary >= first + 60000
        and last_time < boundary <= notified
        and high_id > last_id
        and clock - boundary < 4200
    )


class PageBudget:
    """Share the previous 50 reads/min across bursts without raising the cap."""

    def __init__(self):
        from collections import deque

        self.starts = deque()
        self.credit = 3_600

    def admit(self, at, backlog, *, boundary=False):
        while self.starts and self.starts[0] <= at - 60_000:
            self.starts.popleft()
        if len(self.starts) >= 50:
            return False
        if self.starts:
            elapsed = at - self.starts[-1]
            if elapsed < (500 if backlog >= 450 or boundary else 1200):
                return False
            credit = min(3_600, self.credit + elapsed)
            if credit < 1200:
                return False
            self.credit = credit
        self.credit -= 1200
        self.starts.append(at)
        return True


PAGE_BUDGET = PageBudget()


class DiscontinuousPage(ValueError):
    """A public snapshot is internally inconsistent. No rows can be committed."""


def check_page(rows, expected):
    if not rows or len(rows) > 1000:
        raise ValueError("invalid page size")
    if expected and rows[0]["id"] > expected:
        print("ID_GAP", rows[0]["id"] - expected, flush=True)
        raise ValueError("raw trade gap")
    for i, row in enumerate(rows):
        if row["id"] != rows[0]["id"] + i:
            raise DiscontinuousPage(i, row["id"] - rows[0]["id"] - i)


def verified_suffix(rows, expected, tape):
    """Ignore a stale hole only when the entire overlap is already verified locally."""
    if not expected or not 1 <= len(rows) <= 1000 or rows[0]["id"] >= expected:
        return rows
    base = rows[0]["id"]
    offset = expected - base
    if offset > 1000 or rows[-1]["id"] < expected:
        return rows
    if offset < len(rows) and rows[offset]["id"] == expected:
        return rows
    if any(key not in tape for key in range(base, expected)):
        return rows
    previous = base - 1
    for index, row in enumerate(rows):
        key = row["id"]
        if key >= expected:
            if key != expected:
                return rows
            # check_page still enforces the entire new range before append.
            print("CACHED_OVERLAP", offset, index, flush=True)
            return rows[index:]
        if key <= previous or tape[key][0] != row:
            return rows
        previous = key
    return rows


class PageAdmission:
    """Discard at most two broken snapshots without advancing the tape cursor."""

    def __init__(self):
        self.dropped = 0

    def accept(self, rows, expected):
        try:
            check_page(rows, expected)
        except DiscontinuousPage as exc:
            self.dropped += 1
            print("PAGE_DISCARDED", self.dropped, *exc.args, flush=True)
            if self.dropped > 2:
                raise
            return False
        if self.dropped:
            print("PAGE_RESUMED", self.dropped, flush=True)
            self.dropped = 0
        return True


def recover_closes(minute, lock, done):
    # Only a subsequent real bar proves closure. Retry publication lag once,
    # never a transport failure, conflicting close, or exchange rejection.
    m = minute.start
    with public_session() as client:
        for delay in (450, 2150):
            if done.wait(max(0, (minute.end + delay - now()) / 1000)):
                return
            for sym in SYMS:
                if sym == "SOXL" or sym in minute.bars:
                    continue
                with public.slot():
                    if done.is_set() or now() >= minute.end + 3900:
                        return
                    if sym in minute.bars:
                        continue
                    r = client.get(
                        "https://fapi.binance.com/fapi/v1/klines",
                        params=dict(symbol=sym + "USDT", interval="1m", startTime=m, limit=2),
                        timeout=2,
                        allow_redirects=False,
                    )
                if r.status_code != 200:
                    raise ValueError("close unavailable")
                if int(r.headers["x-mbx-used-weight-1m"]) >= 675:
                    print("QUOTA_HOLD", now(), "close", flush=True)
                    return
                data = r.json()
                if not data or (len(data) == 1 and data[0][0] == m):
                    continue
                if len(data) != 2 or data[1][0] != minute.end:
                    raise ValueError("wrong minute sequence")
                row = data[0]
                at = now()
                if type(row[8]) is not int or row[0] != m or row[6] != m + 59999 or at <= row[6]:
                    raise ValueError("wrong close")
                values = (m, *map(D, row[1:6]), row[6], D(row[7]), row[8], D(row[9]), D(row[10]))
                o, h, l, c = values[1:5]
                if (
                    not all(v.is_finite() for v in values if isinstance(v, D))
                    or not 0 < l <= min(o, c) <= max(o, c) <= h
                    or not 0 <= values[9] <= values[5]
                    or not 0 <= values[10] <= values[7]
                    or row[8] < 0
                ):
                    raise ValueError("bad bar")
                with lock:
                    if sym not in minute.bars:
                        minute.bars[sym] = (values, None, None)
                        minute.last = max(minute.last, at)
                        print("REST_CLOSE", sym, m, at - m - 60000)
                    elif minute.bars[sym][0] != values:
                        raise ValueError("close conflict")


def wait_for_tick(tick, jobs, done):
    """Propagate a reader failure during warmup without waiting for minute close."""
    while not done.is_set():
        for job in jobs:
            if job.done():
                job.result()
        left = tick - now()
        if left <= 0:
            return True
        done.wait(min(0.25, left / 1000))
    return False


class HistoryPrefix:
    """Only retain already closed, read-only history across short reconnects."""

    def __init__(self):
        self.end = None
        self.rows = ()

    def get(self, end, done):
        if self.end is None or not 0 <= end - self.end <= 60 * 60000:
            rows = prefetch_soxl(end, done)
            self.rows, self.end = rows, end
        # future() fetches the remaining tail and checks the full 8382-minute grid.
        return self.rows


HISTORY = HistoryPrefix()


def quiet_observation(stream, minute, prices, tick, latest):
    """Keep a healthy reader only for an isolated, non-decision observation."""
    return (
        tick % 10000 == 5000
        and stream.asof == tick - 5000
        and tick - 5000 <= latest < tick
        and prices.ready(minute, tick - 5000, tick + 4200)
        and tick not in stream.engine.hedge_tape_decision_clocks(
            pd.Timestamp(tick, unit="ms").floor("min")
        )
    )


def run(n, initial=None, *, consumer=None, stop=None):
    from itertools import count

    if n is None and consumer is None:
        raise ValueError("unbounded observation requires supervision")
    if n is not None and not 1 <= n <= 10:
        raise ValueError("observer duration")
    done = stop if stop is not None else threading.Event()
    prefix = HISTORY.get((now() // 60000 + 1) * 60000, done) if n is None else ()
    if done.is_set():
        return
    first = (now() // 60000 + 1) * 60000
    if first - now() < 6000:
        first += 60000

    def windows():
        return count(first, 60000) if n is None else range(first, first + n * 60000, 60000)

    minutes = {m: Minute(m) for m in range(first, first + 180000, 60000)}
    prices = Prints()
    missed = []
    lock = threading.Lock()

    high_id = 0
    first_id = None

    refs = ReferenceCloses()
    notified = 0

    def push_spot():
        while not done.is_set():
            try:
                with connect(SPOT_URL, open_timeout=5, close_timeout=1) as ws:
                    while not done.is_set():
                        try:
                            msg = json.loads(ws.recv(timeout=2))
                        except TimeoutError:
                            continue
                        with lock:
                            refs.add(msg, now(), spot=True)
            except (OSError, ConnectionClosed) as exc:
                print("SPOT_STREAM_RETRY", type(exc).__name__, flush=True)
                done.wait(15)

    def push():
        nonlocal high_id, first_id, notified
        with connect(URL, open_timeout=6, close_timeout=1) as ws:
            while not done.is_set():
                msg = json.loads(ws.recv(timeout=5))
                ts = now()
                data = msg["data"]
                if data["e"] == "aggTrade":
                    last, trade_time = aggregate(msg, ts)
                    with lock:
                        notified = max(notified, trade_time)
                        if first_id is not None:
                            high_id = max(high_id, last)
                    continue
                m = data["k"]["t"] if "k" in data else data["E"] // 60000 * 60000
                with lock:
                    refs.add(msg, ts, spot=False)
                    if data["s"][:-4] not in SYMS:
                        continue
                    if m in minutes:
                        x = minutes[m]
                        sym = data["s"][:-4]
                        if sym == "SOXL" and "k" in data and data["k"]["n"] > 0:
                            if first_id is None:
                                first_id = data["k"]["f"]
                            high_id = max(high_id, data["k"]["L"])
                        previous = x.bars.get(sym)
                        if "k" in data and data["k"]["x"] and previous and previous[1] is None:
                            test = Minute(m)
                            test.add(msg, ts)
                            if test.bad or test.bars[sym][0] != previous[0]:
                                raise ValueError(
                                    (
                                        "late conflict",
                                        sym,
                                        test.bad,
                                        [
                                            i
                                            for i, (a, b) in enumerate(
                                                zip(test.bars.get(sym, [()])[0], previous[0])
                                            )
                                            if a != b
                                        ],
                                    )
                                )
                        else:
                            x.add(msg, ts)

    def pull():
        guard = None
        if Path("/opt/freqtrade").exists():
            from freqtrade.request_guard_http import configured_guard

            guard = configured_guard()
            if guard is None:
                raise ValueError("missing live request guard")
        if done.wait(max(0, (first - 1500 - now()) / 1000)):
            return
        last_time, last_id = 0, None
        admission = PageAdmission()
        budget = PAGE_BUDGET
        with requests.Session() as s:
            while not done.is_set():
                t = now()
                with lock:
                    base = last_id if last_id is not None else (first_id or 1) - 1
                    due = need_page(
                        first, t, last_time, base, high_id, notified,
                        period=10000 if flat_cadence(consumer, t) else 5000,
                    )
                    if due:
                        due = budget.admit(
                            t, high_id - base,
                            boundary=boundary_urgent(first, t, last_time, base, high_id, notified),
                        )
                if not due:
                    done.wait(0.04)
                    continue
                r = read_page(s, guard, done)
                if r is None:
                    return
                at = now()
                r.raise_for_status()
                weight = int(r.headers["x-mbx-used-weight-1m"])
                wait_seconds(t, at, weight)  # Reject invalid weight or clock.
                pause = 0.085  # PageBudget gates both audit and live reads.
                rows = r.json()

                hold = quota_wait(at, weight, guard)
                if hold:
                    print("QUOTA_HOLD", at, weight, hold, flush=True)
                    pause = max(pause, hold)
                with lock:
                    # Never spend additional quota on a known irrecoverable gap.
                    expected = last_id + 1 if last_id is not None else first_id
                    rows = verified_suffix(rows, expected, prices.data)
                    if admission.accept(rows, expected):
                        if last_id is None or rows[-1]["id"] >= last_id:
                            last_time, last_id = rows[-1]["time"], rows[-1]["id"]
                        prices.add(dict(send=t, received=at, data=rows, status=200), at)
                if t // 10000 != at // 10000 or not hasattr(pull, "prev") or t - pull.prev > 9000:
                    print(
                        "QUOTA",
                        at,
                        weight,
                        len(prices.data),
                        "pages60",
                        len(budget.starts),
                        flush=True,
                    )
                    pull.prev = t
                done.wait(pause)

    def fetch_cash():
        prior = None
        for m in windows():
            if done.wait(max(0, (m + 15000 - now()) / 1000)):
                return
            with lock:
                pushed = refs.advance(prior, m)
            with public_session() as client:
                rows = cash(m, client=client, stop=done, pushed=pushed)
                prior = stocks[m] = PreparedCash(rows, m + 60000)

    stocks = {}
    with ThreadPoolExecutor(5) as pool:
        jobs = [pool.submit(job) for job in (push, pull, fetch_cash, push_spot)]
        try:
            print("first", first, flush=True)
            if not wait_for_tick(first + 2500, jobs, done):
                return
            sources = future(first, prefix, done)
            del prefix
            stream = Stream(first + 60000)
            cache = {}
            for m in windows():
                if done.is_set():
                    return
                with lock:
                    minutes.setdefault(m + 120000, Minute(m + 120000))
                    minutes.pop(m - 120000, None)
                    if n is None:
                        cutoff = m - 7260000
                        prices.data = {
                            k: v for k, v in prices.data.items() if v[0]["time"] >= cutoff
                        }
                stocks.pop(m - 60000, None)
                for job in jobs:
                    if job.done():
                        job.result()
                jobs = [job for job in jobs if not job.done() or job.exception() is not None]
                minute = minutes[m]
                jobs.append(pool.submit(recover_closes, minute, lock, done))
                joined = False
                for tick in range(m + 60000, m + 120000, 5000):
                    if not wait_for_tick(tick, jobs, done):
                        return
                    with lock:
                        skip_flat = skip_flat_clock(
                            consumer, tick, now(), joined=joined,
                            minute_bad=minute.bad, tape_bad=prices.bad,
                        )
                    if skip_flat:
                        # The next 10s decision still derives all 5s subwindows
                        # from contiguous raw prints. No order or stale decision.
                        print("FLAT_SKIP_5S", tick, flush=True)
                        continue
                    ready = False
                    while now() < tick + 4200:
                        for job in jobs:
                            if job.done():
                                job.result()
                        with lock:
                            received = now()
                            if (
                                tick <= received < tick + 4200
                                and minute.ready(tick, received)
                                and prices.ready(minute, tick, received)
                            ):
                                ready = True
                                if tick == minute.end and not any(
                                    r["time"] >= tick and at < received
                                    for r, at in prices.data.values()
                                ):
                                    print("CLOSED_BAR_WATERMARK", tick, received - tick, flush=True)
                                rows = minute.rows()
                                prints = [
                                    dict(r, received=at)
                                    for r, at in prices.data.values()
                                    if first <= r["time"] < tick and at <= received
                                ]
                                break
                        done.wait(0.02)
                    if not ready:
                        with lock:
                            if "SOXL" in minute.bars:
                                bar, i, j = minute.bars["SOXL"]
                                a = [prices.data[k][0] for k in range(i, j + 1) if k in prices.data]
                                print(
                                    "TAPE",
                                    i,
                                    j,
                                    len(a),
                                    bar[8],
                                    "vol",
                                    sum(D(r["qty"]) for r in a),
                                    bar[5],
                                    "first",
                                    min(prices.data, default=None),
                                    "last",
                                    max(prices.data, default=None),
                                    flush=True,
                                )
                            latest = max(
                                (r["time"] for r, at in prices.data.values() if at < tick + 4200),
                                default=0,
                            )
                            print(
                                "GATE",
                                tick,
                                "minute",
                                minute.ready(tick, tick + 4200),
                                "last_trade_minus_tick_ms",
                                latest - tick,
                                "marks_bad_tape_high",
                                len(minute.marks),
                                minute.bad,
                                prices.bad,
                                high_id,
                                "missing_bars",
                                sorted(set(SYMS) - set(minute.bars)),
                                flush=True,
                            )
                            if consumer is not None and joined and quiet_observation(
                                stream, minute, prices, tick, latest
                            ):
                                print("SKIP_QUIET_OBSERVATION", tick, flush=True)
                                continue
                        if consumer is not None:
                            raise ValueError("incomplete live clock")
                        missed.append(tick)
                        print(
                            "INCOMPLETE",
                            tick,
                            len(minute.marks),
                            len(minute.bars),
                            minute.bad,
                            prices.bad,
                            flush=True,
                        )
                        continue
                    if not joined:
                        for sym in SYMS:
                            row = rows[sym]
                            if sources[sym]["bars"][-1][0] + 60000 != row[0]:
                                raise ValueError("missing minute")
                            sources[sym]["bars"].append(
                                [float(v) if isinstance(v, D) else v for v in row]
                            )
                            if n is None:
                                del sources[sym]["bars"][: -(8382 if sym == "SOXL" else 180)]
                            sources[sym]["observed"] = minute.last
                        joined = True
                    bars, f = frames(
                        sources,
                        stocks[m],
                        pd.DataFrame(prints),
                        tick,
                        max(stream.start, m - 7260000) if n is None else stream.start,
                        observed=received,
                        cache=cache,
                        wait_ms=4200,
                    )
                    derived_at = now()
                    stream.ingest(bars, f, tick)
                    if tick % 60000 == 0 or now() - tick >= 1000:
                        print(
                            "LATENCY_MS",
                            tick,
                            received - tick,
                            derived_at - received,
                            now() - derived_at,
                            flush=True,
                        )
                    if consumer is not None:
                        print("INPUT_CLOCK", tick, received - tick, flush=True)
                    if tick not in stream.engine.hedge_tape_decision_clocks(
                        pd.Timestamp(tick, unit="ms").floor("min")
                    ):
                        continue
                    if consumer is not None:
                        if done.is_set():
                            return
                        consumer(stream, tick, rows["mark"][4])
                        continue
                    state = dict(
                        positions={},
                        pending_orders={},
                        pending_reductions={},
                        equity=99.0,
                        available_cash=99.0,
                        previous_mark_closes={KEY: float(rows["mark"][4])},
                    )
                    if initial is not None:
                        state = dict(initial, previous_mark_closes=state["previous_mark_closes"])
                    result = stream.decide(tick, state)
                    delay = now() - tick
                    print(
                        "CHECK",
                        tick,
                        "input",
                        received - tick,
                        "total",
                        delay,
                        "timely",
                        delay < 1000,
                        "orders",
                        result,
                        flush=True,
                    )
                    if result:
                        from .bridge609 import instructions

                        print("INTENT_ONLY", instructions(stream, state, result), flush=True)
                        raise ValueError("stop at first intent without a fill source")
                if not joined:
                    raise ValueError("joint close unverified")
            if missed:
                raise ValueError("missing observation clocks")
        finally:
            done.set()
        for job in jobs:
            job.result()


if __name__ == "__main__":
    run(int(sys.argv[1]))

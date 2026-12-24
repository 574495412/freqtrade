"""Binance-only observation variant. Vibe-Trading market feature projection, no order authority."""

from types import SimpleNamespace
from pathlib import Path
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
import time
import pandas as pd
import numpy as np
import requests
from .quota609 import public


def session():
    if Path("/opt/freqtrade").exists():
        from freqtrade.request_guard_http import GuardedSession

        return GuardedSession(max_wait=10)
    return requests.Session()


def get(*args, **kwargs):
    with public.slot(), session() as s:
        return s.get(*args, **kwargs)


NY = ZoneInfo("America/New_York")
KEY = "SOXLUSDT"
MIN = 60000
HORIZONS = (1, 5, 15)


def now():
    return time.time_ns() // 1000000


from functools import lru_cache


@lru_cache(maxsize=1)
def calendar(name):
    if name != "XNYS":
        raise ValueError(name)
    x = pd.read_csv(Path(__file__).with_name("xnys.csv"), index_col="day")
    x.index = pd.to_datetime(x.index)
    x["open"] = pd.to_datetime(x.open, utc=True)
    return SimpleNamespace(schedule=x)


xc = SimpleNamespace(get_calendar=calendar)


SYMS = ("SOXL", "SOXS", "AMD", "MU", "NVDA", "SNDK")
WEIGHTS = {
    "NVDA": 841,
    "AVGO": 828,
    "MU": 700,
    "AMD": 648,
    "AMAT": 585,
    "MRVL": 518,
    "INTC": 413,
    "KLAC": 413,
    "MPWR": 409,
    "TER": 396,
}


def minute(row):
    local = datetime.fromtimestamp(row[0] / 1000, NY)
    n = local.hour * 60 + local.minute
    phase = (
        "pre"
        if 240 <= n < 570
        else "regular"
        if 570 <= n < 960
        else "post"
        if 960 <= n < 1200
        else "overnight"
    )
    return dict(
        timestamp_utc=local.astimezone(timezone.utc).isoformat(),
        trade_session=str(local.date()) + phase,
        open=row[1],
        high=row[2],
        low=row[3],
        close=row[4],
        volume=row[5],
        turnover=row[7],
    )


def reference_delay(at):
    # Leave the start of every five-second window for the raw SOXL tape.
    phase = at % 5000
    return 0 if 1200 <= phase < 3700 else ((1200 - phase) % 5000) / 1000


def cash(end, *, client=None, stop=None, pushed=None):
    pushed = pushed or {}

    def one(sym):
        if sym in pushed:
            return sym, pushed[sym]
        spot = sym in ("SOXL", "SOXS")
        url = (
            "https://api.binance.com/api/v3/klines"
            if spot
            else "https://fapi.binance.com/fapi/v1/klines"
        )

        def fetch(url, **kwargs):
            if client is None:
                return get(url, **kwargs)
            while True:
                with public.slot():
                    delay = reference_delay(now())
                    if not delay and not stop.is_set():
                        return client.get(url, allow_redirects=False, **kwargs)
                if stop.wait(delay):
                    raise InterruptedError("reference stopped")

        r = fetch(
            url,
            params=dict(
                symbol=sym + ("BUSDT" if spot else "USDT"),
                interval="1m",
                endTime=end - 1,
                limit=400,
            ),
            timeout=6,
        )
        r.raise_for_status()
        if int(r.headers["x-mbx-used-weight-1m"]) >= 1500:
            raise ValueError("quota")
        rows = r.json()
        if [x[0] for x in rows] != list(range(end - 400 * 60000, end, 60000)) or any(
            x[6] != x[0] + 59999 for x in rows
        ):
            raise ValueError(sym + " bad clock")
        return sym, dict(observed=now(), bars=list(map(minute, rows)))

    with ThreadPoolExecutor(1) as pool:
        out = dict(pool.map(one, [s for s in (*WEIGHTS, "SOXL", "SOXS") if s != "MPWR"]))
    print("BINANCE_REFERENCE", end, len(out), "pushed", len(pushed), "unknown MPWR", flush=True)
    return out


def _history(client, sym, start, end, stop):
    rows = []
    t = start
    while t < end:
        if stop is not None and stop.is_set():
            raise InterruptedError("history stopped")
        with public.slot():
            r = client.get(
                "https://fapi.binance.com/fapi/v1/klines",
                params=dict(
                    symbol=sym + "USDT",
                    interval="1m",
                    startTime=t,
                    endTime=end - 1,
                    limit=min(1000, (end - t) // MIN),
                ),
                timeout=8,
                allow_redirects=False,
            )
        r.raise_for_status()
        x = r.json()
        if not x or x[0][0] != t or x[-1][0] >= end or x[-1][0] < t:
            raise ValueError("missing minute")
        rows.extend(x)
        t = x[-1][0] + MIN
    if [x[0] for x in rows] != list(range(start, end, MIN)):
        raise ValueError("coverage")
    return rows


def prefetch_soxl(end, stop):
    # Eight full pages end over six hours before the observation window.
    with session() as client:
        return _history(client, "SOXL", end - 8382 * MIN, end - 382 * MIN, stop)


def future(end, prefix=(), stop=None):
    frames = {}
    with session() as client:
        for sym in SYMS:
            n = 8382 if sym == "SOXL" else 180
            start = end - n * MIN
            rows = [x for x in prefix if x[0] >= start] if sym == "SOXL" else []
            if rows and (len(rows) > 8000 or rows[-1][0] >= end - 382 * MIN):
                raise ValueError("overlapping prefix")
            rows.extend(_history(client, sym, start + len(rows) * MIN, end, stop))
            if [x[0] for x in rows] != list(range(start, end, MIN)):
                raise ValueError("coverage")
            frames[sym] = dict(observed=now(), bars=rows)
    return frames


def price_returns(frame, index):
    panel = frame.reindex(pd.date_range(index[0] - pd.Timedelta(minutes=17), index[-1], freq="min"))
    close = panel.close.where(panel.usable.eq(True))
    session = panel.trade_session.where(panel.usable.eq(True))
    by_horizon = {}
    for horizon in HORIZONS:
        stable = session.notna()
        for lag in range(1, horizon + 1):
            stable = stable & session.eq(session.shift(lag))
        by_horizon[horizon] = (
            close.div(close.shift(horizon)).sub(1).where(stable).shift(2).reindex(index)
        )
    return by_horizon


def market_fields(bars):
    good = bars.quote_volume.gt(0)
    if not (
        bars.taker_buy_quote_volume.loc[good].ge(0)
        & bars.taker_buy_quote_volume.loc[good].le(bars.quote_volume.loc[good] + 1e-8)
    ).all():
        raise ValueError("Active buy notional outside total notional")
    flow = (2 * bars.taker_buy_quote_volume - bars.quote_volume).where(good)
    complete = flow.notna().rolling(5).sum().eq(5)
    net = flow.rolling(5).sum()
    move = bars.close.div(bars.open.shift(4)).sub(1).where(complete)
    impact = move.abs().mul(10_000_000_000).div(net.abs().where(net.ne(0)))
    blocks = range(5, 31, 5)
    past_impact = pd.concat([impact.shift(i) for i in blocks], axis=1)
    past_flow = pd.concat([net.abs().where(net.ne(0)).shift(i) for i in blocks], axis=1)
    same = sum(np.sign(flow.shift(i)).eq(np.sign(net)).astype(int) for i in range(5)).where(
        complete
    )
    fields = {
        "flow": net,
        "impact": impact.where(net.ne(0), 0).where(complete),
        "impact_reference": past_impact.median(axis=1, skipna=False),
        "move": move,
        "flow_reference": past_flow.median(axis=1, skipna=False),
        "same_sign_count": same,
    }
    return fields


def flow_impact_exhaustion(panel):
    flow, typical_flow = panel["flow"], panel["flow_reference"]
    impact, typical_impact = panel["impact"], panel["impact_reference"]
    sign = np.sign(flow)
    decline = 1 - impact.div(typical_impact.where(typical_impact.gt(0)))
    eligible = (
        flow.ne(0)
        & flow.abs().ge(typical_flow)
        & decline.gt(0)
        & (panel["same_sign_count"].ge(4) & panel["move"].mul(sign).ge(0))
    )
    known = flow.notna() & typical_flow.notna() & impact.notna() & typical_impact.notna()
    return decline.mul(-sign).where(eligible, 0).where(known)


def flow_price_turn(panel):
    flow = panel["flow"]
    prior = panel["absorption"].shift()
    signs = np.sign(flow)
    observed = prior.notna() & flow.shift().notna()
    qualified = (
        prior.ne(0)
        & flow.ne(0)
        & signs.eq(signs.shift())
        & flow.abs().ge(panel["flow_reference"])
        & panel["same_sign_count"].ge(4)
        & panel["impact_reference"].gt(0)
        & panel["impact"].lt(panel["impact_reference"])
        & panel["move"].mul(signs).lt(0)
    )
    return prior.where(qualified, 0).where(observed)


def combine(bars, registry):
    by_symbol = {symbol: market_fields(frame) for symbol, frame in bars.items()}
    sets = {
        key: pd.DataFrame({symbol: fields[key] for symbol, fields in by_symbol.items()})
        for key in next(iter(by_symbol.values()))
    }
    score = flow_impact_exhaustion(sets)
    subset = {key: rows.iloc[:500] for key, rows in sets.items()}
    pd.testing.assert_frame_equal(score.iloc[:500], flow_impact_exhaustion(subset))
    full = score.notna().all(axis=1)
    sign = np.sign(score.where(full, axis=0))
    state = np.sign(score)
    crossing = sign.ne(sign.shift()) & sign.ne(0) & sign.notna() & sign.shift().notna()
    magnitude = score.abs().where(crossing)
    unique = magnitude.eq(magnitude.max(axis=1), axis=0).sum(axis=1).eq(1)
    winning = pd.Series(index=score.index, dtype=object)
    winning.loc[unique] = magnitude.loc[unique].idxmax(axis=1)
    side = pd.Series(
        {t: int(state.at[t, symbol]) for t, symbol in winning.dropna().items()}, dtype=float
    )
    result = pd.concat(sets | {"score": score}, axis=1)
    result.columns = [f"{name}__{symbol}" for name, symbol in result.columns]
    result["winner"] = winning
    result["side"] = side
    result["full"] = full
    return result, score, None


def compute(frame, reg):
    fields = (
        "flow",
        "flow_reference",
        "impact",
        "impact_reference",
        "same_sign_count",
        "move",
        "score",
    )
    props = {
        key: frame.filter(regex=r"^" + key + r"__").rename(columns=lambda n: n.split("__", 1)[1])
        for key in fields
    }
    props["absorption"] = props.pop("score")
    signal = flow_price_turn(props)
    pd.testing.assert_frame_equal(
        signal.iloc[:900], flow_price_turn({k: f.iloc[:900] for k, f in props.items()})
    )
    full = signal.notna().all(axis=1)
    magnitude = signal.abs().where(signal.ne(0)).where(full, axis=0)
    unique = magnitude.eq(magnitude.max(axis=1), axis=0).sum(axis=1).eq(1)
    winners = pd.Series(index=frame.index, dtype=object)
    winners.loc[unique] = magnitude.loc[unique].idxmax(axis=1)
    side = pd.Series(
        {at: int(np.sign(signal.at[at, code])) for at, code in winners.dropna().items()},
        dtype=float,
    )
    return signal.assign(winner=winners, side=side, full=full), props["absorption"]


reg = None


def fields(b):
    valid = b.impact_full & b.impact_full.shift(fill_value=False) & b.turn_full
    out = pd.DataFrame({"valid": valid}, index=b.index)
    for k, name in [("impact", "absorption"), ("turn", "turn")]:
        for col in ["winner", "side"]:
            out[name + "_" + col] = b[k + "_" + col].where(valid)
    return out


def lookup(b, t, *, local=True):
    """As-of minute strictly before each tick. A missing slot is never evidence against entry."""
    assert b.index.is_monotonic_increasing and b.index.is_unique
    minute = t.floor("min") + pd.Timedelta(seconds=1)
    last = minute.where(minute < t, minute - pd.Timedelta(minutes=1))
    assert ((last < t) & (last > t - pd.Timedelta(seconds=60))).all()
    state = pd.DataFrame(index=t)
    for k in ["absorption", "turn"]:
        winner = b[k + "_winner"]
        mask = winner.eq(KEY) if local and k == "turn" else winner.notna()
        events = b.index[mask]
        j = events.searchsorted(t, side="left") - 1
        found = j >= 0
        at = pd.Series(pd.NaT, index=t, dtype="datetime64[ns, UTC]")
        if len(events):
            at.loc[found] = events[j[found]]
        at = at.where(at > t - pd.Timedelta(minutes=5))
        sw = winner.reindex(at).set_axis(t)
        direction = b[k + "_side"].reindex(at).set_axis(t)
        state[k + "_last"] = at
        state[k + "_winner"] = sw
        state[k] = sw.eq(KEY) & direction.eq(-1)
    valid = b.valid.rolling(5).sum().eq(5).reindex(last, fill_value=False).to_numpy()
    state["complete"] = valid
    state["permitted"] = state.absorption | state.turn
    return state


def gate(d, f):
    assert f.index.is_unique and f.index.is_monotonic_increasing
    t = pd.to_datetime(d.sent, unit="ms", utc=True)
    local = t.dt.tz_convert("America/New_York")
    active = local.dt.hour.ge(4) & (local.dt.hour * 60 + local.dt.minute).lt(570)
    sessions = xc.get_calendar("XNYS").schedule
    active &= local.dt.tz_localize(None).dt.normalize().isin(sessions.index.tz_localize(None))
    x = f.reindex(t.dt.floor("min")).set_axis(d.index)
    ok = active & x.conflict.eq(False) & x.SOXL.gt(0) & x.SOXS.lt(0)
    return d[~d.entry | ok].reset_index(drop=True)


def generate(b, p, f, up):
    ok = (~p.gap) & (p.n > 0) & (p.net * p.net >= 4 * p.n)
    sell = ok & (p.net < 0) & (p.px * 1000 <= p.op * 999)
    px = (p.px * 100).round().astype("int64")
    op = (p.op * 100).round().astype("int64")
    assert ((p.px * 100 - px).abs() < 1e-5).all() and ((p.op * 100 - op).abs() < 1e-5).all()
    buy = ok & (p.net > 0) & ((px * 1000 >= op * 1001) if up else (px <= op))
    x = gate(p.loc[buy, ["sent", "px"]].assign(entry=True), f)
    m = lookup(fields(b), pd.to_datetime(x.sent.to_numpy(), unit="ms", utc=True))
    used = set()
    events = []
    for r in m[m.complete & m.permitted].itertuples():
        keys = {(k, getattr(r, k + "_last")) for k in ["absorption", "turn"] if getattr(r, k)}
        if keys - used:
            events.append(r.Index.value // 1000000)
            used.update(keys)
    d = p.loc[sell | p.sent.isin(events), ["sent", "px"]].copy()
    d["entry"] = d.sent.isin(events)
    assert d.entry.sum() == len(events)
    return d.reset_index(drop=True)


def signals(d, b, f, lag):
    t = d.index.to_numpy() - lag * 60000
    cert = d.confirmed & d.arm.eq(0)

    def stamp(sym, sign):
        q = b[b.impact_winner.eq(sym)]
        return q.index.to_series().where(q.impact_side == sign).reindex(b.index, method="ffill")

    x = stamp("SOXLUSDT", -1)
    y = stamp("SOXSUSDT", 1)
    z = b.index.to_series().where(b.impact_winner.notna()).ffill()
    m = pd.DataFrame(dict(own=x, inverse=y, last=z))
    m["complete"] = b.impact_full.rolling(6).sum().eq(6)
    m.index = m.index.as_unit("ms").asi8
    for k in ["own", "inverse", "last"]:
        m[k] = m[k].array.as_unit("ms").asi8
    a = (
        m.join(f[["flow", "flow_reference", "same_sign_count"]])
        .reindex(((t - 1001) // 60000) * 60000 + 1000)
        .set_axis(d.index)
    )
    pair = cert & a.complete & (a.own > t - 300000) & (a.own < a.inverse) & (a.inverse == a["last"])
    sell = cert & ~pair & a.flow.lt(0)
    strong = sell & (-a.flow >= a.flow_reference) & a.same_sign_count.ge(4)
    out = pd.DataFrame(dict(pair=pair, sell=sell, strong=strong))
    for k in list(out):
        out[k + "_first"] = out[k] & (
            ~out[k].shift(fill_value=False) | out.index.to_series().diff().ne(5000)
        )
    return out


def screen(d):
    ts = pd.to_datetime(d.index, unit="ms", utc=True).tz_convert("America/New_York")
    day = ts.tz_localize(None).normalize()
    schedule = xc.get_calendar("XNYS").schedule.loc[day.min() : day.max()]
    x = d.assign(day=day)
    x = x[(ts.hour >= 4) & (ts.tz_convert("UTC") < schedule.open.reindex(day).array)].copy()
    seen = x.groupby("day").strength.max().reindex(schedule.index)
    hurdle = seen.shift().rolling(5).median()
    x["threshold"] = x.day.map(hurdle)
    x["pass_gate"] = np.isfinite(x.strength) & (x.strength > x.threshold)
    x["released"] = x.pass_gate & x.pass_gate.groupby(x.day).cumsum().eq(1)
    x["earlier_max"] = x.groupby("day").strength.transform(lambda s: s.cummax().shift())
    return x


def build(g, b, f, weighted):
    t = g.index.to_numpy()
    g = g.copy()
    g["confirmed"] = g.pair.eq(1)
    mirror = g.inverse & g.arm.eq(0)
    if weighted is not None:
        w = weighted.reindex(pd.to_datetime(t, unit="ms", utc=True).floor("min"))
        valid = w.conflicting_members.eq(0)
        g["confirmed"] &= (valid & w.weighted_lower.gt(0)).to_numpy()
        mirror &= (valid & w.weighted_upper.lt(0)).to_numpy()
    h = signals(g, b, f, 0)
    # Reverse winner directions for the symmetric long sequence.
    rev = b.copy()
    rev["impact_side"] = -rev.impact_side
    g["confirmed"] = mirror
    long = signals(g, rev, f, 0).pair
    a = f.reindex(((t - 1001) // 60000) * 60000 + 1000).set_axis(g.index)
    buy = mirror & ~long & a.flow.gt(0) & a.flow.ge(a.flow_reference) & a.same_sign_count.ge(4)
    rows = []
    for kind, positive, negative in [
        ("split", long, h.pair_first),
        ("direct", buy, h.strong_first),
    ]:
        first = positive & (
            ~positive.shift(fill_value=False) | positive.index.to_series().diff().ne(5000)
        )
        d = g.loc[first | negative, ["px"]].copy()
        d["side"] = first.loc[d.index].astype(int) * 2 - 1
        d["mechanism"] = kind
        rows.append(d)
    y = pd.concat(rows).sort_index()
    assert y.index.is_unique
    y["strength"] = (a.flow.abs() / a.flow_reference).reindex(y.index)
    x = src.screen(y)
    return x[~x.duplicated(["day", "side", "mechanism"])][["px", "side", "mechanism"]].reset_index()


def opening(events, calendar):
    day = (
        pd.to_datetime(events.sent, unit="ms", utc=True)
        .dt.tz_convert("America/New_York")
        .dt.tz_localize(None)
        .dt.normalize()
    )
    delta = day.map(calendar.open_ms) - events.sent
    assert delta.gt(0).all()
    return events.side.ne(-1) | delta.lt(7200000)


def state(g):
    ts = g.index.as_unit("ms").asi8 + MIN
    assert (np.diff(ts) == MIN).all()
    cash = g.volume * g.close

    def vwap(n):
        vol = g.volume.rolling(n).sum()
        return cash.rolling(n).sum() / vol.where(vol > 0)

    def sign(x, y):
        return (x > y).astype(int) - (x < y).astype(int)

    hours = cash.rolling(60).sum()[ts % 3600000 == 0]
    surge = hours > hours.shift().rolling(24).max()
    active = (
        surge.rolling(24, min_periods=1)
        .max()
        .reindex(g.index, method="ffill")
        .fillna(0)
        .astype(bool)
    )
    prior = g.shift()
    bull = g.close > prior.high.rolling(1440).max()
    bear = g.close < prior.low.rolling(1440).min()
    channel = (
        pd.Series(np.select([bull, bear], [1.0, -1.0], default=np.nan), index=g.index)
        .ffill()
        .fillna(0)
        .astype(int)
    )
    out = pd.DataFrame(
        dict(
            active=active,
            channel=channel,
            day=sign(g.close, g.close.shift(1440)),
            vwap=sign(vwap(60), vwap(1440).shift(60)),
        )
    )
    out.index = ts
    return out


def summarize(t, ids, prices, directions, period):
    bin_end = (t // period + 1) * period
    first = np.r_[0, np.flatnonzero(np.diff(bin_end)) + 1]
    last = np.r_[first[1:] - 1, len(t) - 1]
    return pd.DataFrame(
        dict(
            lo=ids[first],
            hi=ids[last],
            op=prices[first],
            px=prices[last],
            last=t[last],
            net=np.add.reduceat(directions, first),
            n=last - first + 1,
        ),
        index=bin_end[first],
    )


def mirrors(df, bids, st, memory=None):
    """Causal reset/expiry clock of quote204, participation 1%, strict limit crossing."""
    if memory is None:
        memory = {}
    events = set()
    renew = []
    times = df.time.to_numpy()
    p = df.price.astype(float).to_numpy()
    ticks = bids.t.to_numpy()
    for buy in (True, False):
        side = 1 if buy else -1
        prices = np.array([round(100 * round(x * (0.996 if buy else 1.004), 2)) for x in bids.px])
        eligible = (df.isBuyerMaker.to_numpy() == buy) & (
            df.qty.astype(float).to_numpy() * 0.01 >= 0.01
        )
        if not len(ticks):
            continue
        resume, prior = memory.get(side, (ticks[0], None))
        if resume < ticks[0] and side in memory:
            raise ValueError("lost live quote anchor")
        i = ticks.searchsorted(resume)
        while i < len(ticks):
            a = ticks[i]
            c = prices[i]
            j = ticks.searchsorted(a + 7200000)
            follow = prices[i + 1 : j] * 10000
            changes = np.flatnonzero(follow >= 10040 * c if buy else follow <= 9960 * c)
            reset = len(changes) > 0
            end = ticks[i + 1 + changes[0]] if reset else a + 7200000
            l, r = times.searchsorted([a + 1000, end + int(reset)])
            k = np.flatnonzero(eligible[l:r] & ((p[l:r] < c / 100) if buy else (p[l:r] > c / 100)))
            # The final tick is still mutable, including a same-ms print on reset.
            if (times[l + k[0]] if len(k) else end) >= ticks[-1]:
                memory[side] = (a, prior)
                break
            if not len(k) and not reset:
                memory[side] = (end, "expire")
                i = j
                prior = "expire"
                continue
            at = times[l + k[0]] if len(k) else end
            t = (at // 10000 + 1) * 10000
            events.add(t)
            if len(k) and prior == "reset" and t in ticks:
                z = st.loc[t // 60000 * 60000]
                if z.active and z.day == side and z.vwap == side:
                    renew.append((t, side))
            prior = "fill" if len(k) else "reset"
            memory[side] = (t, prior)
            i = ticks.searchsorted(t)
    floor = st.index.min()
    memory["events"] = {
        t for t in memory.get("events", set()) | (events & set(ticks)) if t >= floor
    }
    memory["renew"] = {item for item in memory.get("renew", set()) | set(renew) if item[0] >= floor}
    return pd.DataFrame(dict(t=sorted(memory["events"]))), pd.DataFrame(
        sorted(memory["renew"]), columns=["t", "side"]
    )


src = SimpleNamespace(screen=screen)
ops = SimpleNamespace(lookup=lookup, fields=fields)


def create(b, bars, a, ret):
    idx = pd.to_datetime(a.t.to_numpy(), unit="ms", utc=True)
    cash = ret["SOXL"].reindex(idx)
    valid = bars.volume.gt(0).rolling(6).sum().eq(6)
    fut = (bars.close / bars.close.shift(5) - 1).where(valid).shift(2).reindex(idx)
    clocks = pd.to_datetime(
        np.repeat(idx.as_unit("ms").asi8, 6) + np.tile(np.arange(6) * 10000, len(idx)),
        unit="ms",
        utc=True,
    ).as_unit("ns")
    s = lookup(fields(b), clocks)
    times = []
    for arm in ["absorption", "turn"]:
        times.append(s[arm + "_last"].where(s.complete & s[arm]).array.as_unit("ms").asi8)
    t = clocks.as_unit("ms").asi8
    last = np.maximum(np.maximum(*times), 0)
    assert (last < t).all() and ((last == 0) | (t - last < 300000)).all()
    return pd.DataFrame(dict(t=t, last=last, edge=np.repeat((fut - cash).to_numpy(), 6)))


def frames(future, cash, prints, at, start, *, observed=None, cache=None, wait_ms=1000):
    if observed is None:
        observed = at
    if not (0 < wait_ms <= 4200 and at <= observed < at + wait_ms):
        raise ValueError("late acquisition")
    current = at // 60000 * 60000
    if not 2025 <= pd.Timestamp(at, unit="ms").year <= 2028:
        raise ValueError("refresh calendar")
    if max(r["observed"] for r in [*cash.values(), *future.values()]) > observed:
        raise ValueError("late input")
    identity = (current, tuple(r["observed"] for r in [*cash.values(), *future.values()]))
    if cache is None:
        cache = {}
    if cache.get("at") != identity:
        cache.pop("derived", None)
        cache["derived"] = _closed(future, cash, current)
        cache["at"] = identity
    base, board, flow, bounds, etf, sp, confirm, st, allowed = cache["derived"]
    df = prints[(prints.received <= observed) & (prints.time < at)].copy()
    t = df.time.to_numpy()
    ids = df.id.to_numpy()
    p = df.price.astype(float).to_numpy()
    if not len(t) or (np.diff(t) < 0).any() or (np.diff(ids) != 1).any() or at - t[-1] > 10000:
        raise ValueError("incomplete tape")
    f = summarize(t, ids, p, 1 - 2 * df.isBuyerMaker.astype(int).to_numpy(), 5000)
    f["gap"] = (f.hi - f.lo + 1 != f.n) | f.lo.ne(f.hi.shift() + 1)
    pulse = f[(f.index >= start) & (f.index <= at)].rename_axis("sent").reset_index()
    trial = generate(board, pulse, etf, True)
    g = pulse[pulse.px.gt(0) & ~pulse.gap].set_index("sent")[["px"]]
    tt = pd.to_datetime(g.index, unit="ms", utc=True)
    e = etf.reindex(tt.floor("min")).set_axis(g.index)
    g["pair"] = ((e.SOXL > 0) & (e.SOXS < 0) & ~e.conflict).astype(int)
    g["inverse"] = (e.SOXL < 0) & (e.SOXS > 0) & ~e.conflict
    u = ops.lookup(ops.fields(board), tt)
    g["arm"] = np.where(u.complete, u.permitted.astype(int), -1)
    events = build(g, board, flow, bounds)
    dates = xc.get_calendar("XNYS").schedule
    cal = pd.DataFrame(dict(open_ms=dates.open.array.as_unit("ms").asi8), index=dates.index)
    gap = events[opening(events, cal)].reset_index(drop=True)

    def snap(lag):
        ticks = np.arange(((start + 9999) // 10000) * 10000, at + 1, 10000)
        ix = t.searchsorted(ticks - lag) - 1
        ok = (ix >= 0) & (ticks - t[ix] <= 10000)
        return pd.DataFrame(dict(t=ticks[ok], px=p[ix[ok]]))

    bids = snap(1000)
    impulse, rearm = mirrors(df, bids, st, cache.setdefault("quotes", {}))
    result = dict(
        **allowed,
        trial_market=trial,
        spreads=sp,
        confirm=confirm[confirm.t <= at],
        gap=gap,
        bid_seconds=bids,
        confirmed=snap(0),
        impulse_session_low=impulse,
        rearm_session_low=rearm,
    )
    return base, result


def _closed(future, cash, current):
    sources = {}
    for s in SYMS:
        x = pd.DataFrame(future[s]["bars"])
        x.index = pd.to_datetime(x[0], unit="ms", utc=True)
        x = x[[1, 2, 3, 4, 5, 7, 10]].astype(float)
        x.columns = [
            "open",
            "high",
            "low",
            "close",
            "volume",
            "quote_volume",
            "taker_buy_quote_volume",
        ]
        if (
            x.index[-1].value // 1000000 + 60000 != current
            or not (np.diff(x.index.as_unit("ms").asi8) == 60000).all()
        ):
            raise ValueError("missing close")
        sources[s + "USDT"] = x
    base = sources["SOXLUSDT"]
    b = combine({s: x.iloc[-180:] for s, x in sources.items()}, reg)[0]
    b.index = b.index + pd.Timedelta(seconds=61)
    turn = compute(b, reg)[0]
    board = pd.DataFrame(
        dict(
            impact_winner=b.winner,
            impact_side=b.side,
            impact_full=b.full,
            turn_winner=turn.winner,
            turn_side=turn.side,
            turn_full=turn.full,
        ),
        index=b.index,
    )
    flow = pd.DataFrame(market_fields(base))
    flow.index = flow.index.as_unit("ms").asi8 + 61000
    if isinstance(cash, PreparedCash):
        if cash.current != current:
            raise ValueError("wrong reference minute")
        ret, bounds, etf, sp = cash.features
    else:
        ret, bounds, etf, sp = reference_features(cash, current)
    confirm = create(board, base, sp, ret)
    st = state(base)
    allowed = {
        name: (st.active & st.channel.eq(side) & st.vwap.eq(side) & st.day.eq(side)).to_frame(
            "allowed"
        )
        for side, name in [(-1, "bearish"), (1, "bullish")]
    }
    return base, board, flow, bounds, etf, sp, confirm, st, allowed


class PreparedCash(dict):
    """Precompute only independently observed reference bars before the futures close."""

    def __init__(self, rows, current):
        super().__init__(rows)
        self.current = current
        self.features = reference_features(self, current)


def reference_features(cash, current):
    ret = {}
    for sym in (*WEIGHTS, "SOXL", "SOXS"):
        if sym == "MPWR" and sym not in cash:
            ret[sym] = pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))
            continue
        x = pd.DataFrame(cash[sym]["bars"])
        x.index = pd.to_datetime(x.timestamp_utc, utc=True)
        if (
            not x.index.is_unique
            or not x.index.is_monotonic_increasing
            or x.index[-1].value // 1000000 >= current
        ):
            raise ValueError("cash clock")
        for c in ("open", "high", "low", "close", "volume", "turnover"):
            x[c] = pd.to_numeric(x[c])
        x["usable"] = (
            x.low.gt(0)
            & x.high.ge(x[["open", "close"]].max(axis=1))
            & x.low.le(x[["open", "close"]].min(axis=1))
            & x.volume.gt(0)
            & x.turnover.gt(0)
        )
        ret[sym] = price_returns(
            x, pd.date_range(x.index[0], pd.Timestamp(current, unit="ms", tz="UTC"), freq="min")
        )[5]
    w = pd.Series(WEIGHTS)
    votes = np.sign(pd.DataFrame(ret)[w.index])
    bounds = pd.DataFrame(
        dict(
            weighted_lower=votes.fillna(-1).dot(w),
            weighted_upper=votes.fillna(1).dot(w),
            conflicting_members=0,
        )
    )
    etf = pd.DataFrame(dict(SOXL=ret["SOXL"], SOXS=ret["SOXS"], conflict=False))
    z0 = gate(pd.DataFrame(dict(sent=etf.index.as_unit("ms").asi8, entry=True)), etf)
    z0["spread"] = (
        (ret["SOXL"] - ret["SOXS"]).reindex(pd.to_datetime(z0.sent, unit="ms", utc=True)).to_numpy()
    )
    sp = z0.dropna().rename(columns={"sent": "t"})[["t", "spread"]]
    return ret, bounds, etf, sp


class Minute:
    def __init__(self, start):
        if start % 60000:
            raise ValueError("unaligned")
        self.start = start
        self.end = start + 60000
        self.marks = {}
        self.bars = {}
        self.last = 0
        self.bad = False

    def add(self, msg, received):
        data = msg["data"]
        t = data["E"]
        symbol = data["s"]
        if data["e"] == "markPriceUpdate":
            if not self.start <= t < self.end:
                return
            valid = symbol == "SOXLUSDT" and msg["stream"] == "soxlusdt@markPrice@1s"
            table, key, v = self.marks, (t - self.start) // 1000, D(data["p"])
            valid = valid and v.is_finite() and v > 0
        elif data["e"] == "kline":
            k = data["k"]
            if k["t"] != self.start or k["x"] is not True:
                return
            valid = (
                symbol in [s + "USDT" for s in SYMS]
                and k["s"] == symbol
                and k["i"] == "1m"
                and msg["stream"] == symbol.lower() + "@kline_1m"
                and k["T"] == self.end - 1
                and t >= self.end - 1
            )
            o, h, l, c, vol, q, buy, bq = [
                D(k[x]) for x in ("o", "h", "l", "c", "v", "q", "V", "Q")
            ]
            valid = valid and all(x.is_finite() for x in (o, h, l, c, vol, q, buy, bq))
            valid = (
                valid and 0 < l <= min(o, c) <= max(o, c) <= h and 0 <= buy <= vol and 0 <= bq <= q
            )
            valid = (
                valid
                and type(k["n"]) is int
                and k["n"] >= 0
                and (not k["n"] or k["L"] - k["f"] + 1 == k["n"])
            )
            v = ((self.start, o, h, l, c, vol, k["T"], q, k["n"], buy, bq), k["f"], k["L"])
            table, key = self.bars, symbol[:-4]
        else:
            raise ValueError("unexpected stream")
        if not valid or t > received or (key in table and table[key] != v):
            self.bad = True
            return
        if key not in table:
            table[key] = v
            self.last = max(received, self.last)

    def ready(self, decision, deadline):
        return (
            not self.bad
            and decision // 60000 * 60000 == self.end
            and len(self.marks) == 60
            and len(self.bars) == len(SYMS)
            and self.last < deadline
        )

    def rows(self):
        if not self.ready(self.end, self.last + 1):
            raise ValueError("incomplete minute")
        p = self.marks
        result = {k: list(v[0]) for k, v in self.bars.items()}
        result["mark"] = [
            self.start,
            p[0],
            max(p.values()),
            min(p.values()),
            p[59],
            0,
            self.end - 1,
            0,
            60,
            0,
            0,
        ]
        return result


class Prints:
    def __init__(self):
        self.data = {}
        self.bad = False

    def add(self, page, received):
        if page["status"] != 200 or page["send"] > page["received"]:
            self.bad = True
            return
        for row in page["data"]:
            key = row["id"]
            if self.data.setdefault(key, (row, received))[0] != row or row["time"] > received:
                self.bad = True

    def ready(self, minute, decision, deadline):
        if self.bad or not minute.ready(decision, deadline):
            return False
        bar, i, last = minute.bars["SOXL"]
        first = i
        if not bar[8] or last - i + 1 != bar[8]:
            return False
        prices = []
        vol = D(0)
        prev = minute.start
        while i in self.data:
            r, seen = self.data[i]
            t = r["time"]
            if seen >= deadline or t < prev or (i <= last) != (t < minute.end):
                return False
            if i <= last:
                price, qty = D(r["price"]), D(r["qty"])
                if not price.is_finite() or not qty.is_finite() or min(price, qty) <= 0:
                    return False
                prices.append(price)
                vol += qty
            if t >= decision:
                return (prices[0], max(prices), min(prices), prices[-1], vol) == bar[1:6]
            if i == last and decision == minute.end:
                # An exchange-finalized SOXL minute is an independent end-of-range
                # witness: its exact first/last IDs, count, OHLCV and all 60 mark
                # seconds prove the closed interval without requiring a *new*
                # trade at/after the boundary. Do not use this proof inside the
                # next minute; it says nothing about trades after its close.
                if (prices[0], max(prices), min(prices), prices[-1], vol) != bar[1:6]:
                    return False
                if decision - t > 10000:
                    return False  # Same freshness requirement as frames().
                # An already observed print outside the finalized ID range but
                # inside the closed minute is contradictory, not a quiet tape.
                return not any(
                    (key < first or key > last)
                    and minute.start <= row["time"] < minute.end
                    and observed <= deadline
                    for key, (row, observed) in self.data.items()
                )
            prev = t
            i += 1
        return False


def wait_seconds(sent_ms, received_ms, used):
    """Poll sparsely between 5 s observation points. Never raise the 1500 guard."""
    if received_ms < sent_ms or not 0 <= used <= 1500:
        raise ValueError("quota or clock")
    phase = received_ms % 5000
    interval = 1000 if used >= 1200 else (250 if phase < 950 or phase >= 4750 else 900)
    delay = max(85, sent_ms + interval - received_ms)
    if used < 1200 and 950 <= phase < 4750:
        delay = min(delay, max(85, 4750 - phase))
    return delay / 1000

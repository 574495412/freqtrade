"""Public streams only. Aggregates schedule raw reads, never replace individual fills."""

from decimal import Decimal
from datetime import datetime, timezone
from .market609 import WEIGHTS, SYMS, minute

FUTURES = tuple(s for s in WEIGHTS if s != "MPWR")
SYMBOLS = {s + "USDT": s for s in FUTURES} | {"SOXLBUSDT": "SOXL", "SOXSBUSDT": "SOXS"}
SPOT_URL = "wss://stream.binance.com:443/stream?streams=soxlbusdt@kline_1m/soxsbusdt@kline_1m"
FUTURES_URL = (
    "wss://fstream.binance.com/market/stream?streams="
    + "/".join(s.lower() + "usdt@kline_1m" for s in dict.fromkeys(SYMS + FUTURES))
    + "/soxlusdt@markPrice@1s/soxlusdt@aggTrade"
)


def aggregate(msg, received):
    x = msg["data"]
    if (
        msg["stream"] != "soxlusdt@aggTrade"
        or x["s"] != "SOXLUSDT"
        or x["e"] != "aggTrade"
        or not 0 < x["T"] <= x["E"] <= received
        or not 0 < x["f"] <= x["l"]
        or any(type(x[k]) is not int for k in ("T", "E", "f", "l"))
    ):
        raise ValueError("invalid trade notification")
    return x["l"], x["T"]


class ReferenceCloses:
    def __init__(self):
        self.rows = {}

    def add(self, msg, received, *, spot):
        x = msg["data"]
        if x["e"] != "kline" or x["s"] not in SYMBOLS or x["k"]["x"] is not True:
            return
        sym = SYMBOLS[x["s"]]
        k = x["k"]
        m = k["t"]
        if (
            spot != (sym in ("SOXL", "SOXS"))
            or k["s"] != x["s"]
            or msg["stream"] != x["s"].lower() + "@kline_1m"
            or k["i"] != "1m"
            or m % 60000
            or k["T"] != m + 59999
            or not k["T"] <= x["E"] <= received
        ):
            raise ValueError("invalid reference clock")
        vals = [Decimal(k[f]) for f in ("o", "h", "l", "c", "v", "q")]
        o, h, l, c, v, q = vals
        if not (
            all(d.is_finite() for d in vals)
            and 0 < l <= min(o, c) <= max(o, c) <= h
            and min(v, q) >= 0
        ):
            raise ValueError("invalid reference close")
        row = minute([m, *vals[:5], k["T"], q])
        bucket = self.rows.setdefault(m, {})
        if bucket.setdefault(sym, (row, received))[0] != row:
            raise ValueError("conflicting reference")
        for old in list(self.rows):
            if old < m - 120000:
                del self.rows[old]

    def advance(self, prior, end):
        if prior is None or prior.current != end:
            return {}
        out = {}
        for sym, (row, at) in self.rows.get(end - 60000, {}).items():
            bars = prior[sym]["bars"]
            if (
                len(bars) != 400
                or bars[-1]["timestamp_utc"]
                != datetime.fromtimestamp((end - 120000) / 1000, timezone.utc).isoformat()
            ):
                raise ValueError("stale reference window")
            out[sym] = dict(observed=at, bars=bars[1:] + [row])
        return out

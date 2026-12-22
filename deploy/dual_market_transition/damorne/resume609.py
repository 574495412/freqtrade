"""Non-executable snapshots of v609 execution state. Rebuild market inputs on reconnect."""

import hashlib
import json
import math
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import numpy as np
import pandas as pd
from .stream609 import FIELDS

VERSION = hashlib.sha256(Path(__file__).with_name("native609.py").read_bytes()).hexdigest()


def encode(v):
    if isinstance(v, np.generic):
        return encode(v.item())
    if v is None or type(v) in (bool, str, int):
        return v
    if isinstance(v, float):
        if not math.isfinite(v):
            raise ValueError("nonfinite strategy state")
        return v
    if isinstance(v, Decimal) and v.is_finite():
        return ["money", str(v)]
    if isinstance(v, pd.Timestamp):
        return ["time", v.value]
    if hasattr(v, "_asdict"):
        return ["record", encode(v._asdict())]
    if isinstance(v, SimpleNamespace):
        return ["record", encode(vars(v))]
    if isinstance(v, dict):
        return ["map", [[encode(k), encode(x)] for k, x in v.items()]]
    if type(v) in (list, tuple, set):
        return [type(v).__name__, [encode(x) for x in v]]
    raise ValueError("unknown native state type " + type(v).__name__)


def decode(v):
    if not isinstance(v, list):
        if v is None or type(v) in (str, int, bool) or isinstance(v, float) and math.isfinite(v):
            return v
        raise ValueError("invalid primitive")
    kind, value = v
    if kind == "money" and Decimal(value).is_finite():
        return Decimal(value)
    if kind == "time":
        return pd.Timestamp(value, unit="ns")
    if kind == "record":
        return SimpleNamespace(**decode(value))
    if kind == "map":
        return {decode(k): decode(x) for k, x in value}
    if kind in ("tuple", "list", "set"):
        return {"tuple": tuple, "list": list, "set": set}[kind](decode(x) for x in value)
    raise ValueError("invalid snapshot type")


def excluded(side):
    return set(FIELDS[side].split()) | {"book", "start", "cut", "down", "returns"}


def capture(engine, long_order, stamp, cursor):
    saved = {}
    for side, book in engine.books.items():
        saved[side] = {k: v for k, v in vars(book).items() if k not in excluded(side)}
    data = (VERSION, stamp, cursor, engine.limits, saved, long_order)
    payload = json.dumps(encode(data), allow_nan=False, separators=(",", ":"))
    return payload, hashlib.sha256(payload.encode()).hexdigest()


def load(row, stamp, cursor):
    payload, digest = row
    if hashlib.sha256(payload.encode()).hexdigest() != digest:
        raise ValueError("checkpoint integrity")
    version, t, c, limits, books, leg = decode(json.loads(payload))
    if (version, t, c) != (VERSION, stamp, cursor) or set(books) != set(FIELDS):
        raise ValueError("checkpoint mismatch")
    if not set(limits) <= set(FIELDS) or any(
        type(x) != int or not 1 <= x <= 25 for x in limits.values()
    ):
        raise ValueError("invalid saved leverage")
    for side, attrs in books.items():
        if any(k.startswith("_") or k in excluded(side) for k in attrs):
            raise ValueError("non-execution state")
    return limits, books, leg


def restore(stream, saved, stamp):
    limits, books, _ = saved
    for side, attrs in books.items():
        book = stream.engine.books[side]
        if not (set(vars(book)) - excluded(side)) <= set(attrs):
            raise ValueError("incomplete native checkpoint")
        for k, v in attrs.items():
            if callable(getattr(book, k, None)):
                raise ValueError("invalid book attribute")
            setattr(book, k, v)
    stream.engine.limits = dict(limits)
    stream.last = stamp

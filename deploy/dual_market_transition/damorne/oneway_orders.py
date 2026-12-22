"""Side-effect-free SOXL intent translation. Does not hold credentials or submit orders."""

import hashlib
from decimal import Decimal as D
from dataclasses import dataclass


@dataclass(frozen=True)
class Instruction:
    params: dict
    earliest_ms: int
    cancel_ms: int
    reducing: bool


def value(x):
    a = D(str(x))
    if not a.is_finite():
        raise ValueError("nonfinite")
    return a


def grid(x):
    a = value(x)
    if a <= 0 or a != a.quantize(D(".01")):
        raise ValueError("price or quantity off grid")
    return a


def translate(e, *, namespace, signed_position, outstanding_reductions, mark, now_ms):
    if (
        e["event_type"] != "tape_order_submitted"
        or e["symbol"] != "SOXL-USDT"
        or not namespace
        or e["position_side"] not in ("LONG", "SHORT")
        or e["side"] not in ("buy", "sell")
        or e.get("execution", "passive") not in ("passive", "aggressive")
    ):
        raise ValueError("unsupported instruction")
    held = value(signed_position)
    reserved = value(outstanding_reductions)
    if reserved < 0 or reserved > abs(held):
        raise ValueError("reservation drift")
    sign = 1 if e["position_side"] == "LONG" else -1
    if held * sign < 0:
        raise ValueError("must confirm flat before reversal")
    reducing = (e["side"] == "sell") == (sign == 1)
    px, q = grid(e["limit_price"]), grid(e["quantity"])
    if q > 50000 or value(mark) <= 0:
        raise ValueError("size or mark invalid")
    if reducing:
        if q + reserved > abs(held):
            raise ValueError("over-close")
    elif q * px < 5:
        raise ValueError("entry below minimum")
    if e["side"] == "buy" and px > value(mark) * D("1.03"):
        raise ValueError("buy above band")
    if e["side"] == "sell" and px < value(mark) * D(".97"):
        raise ValueError("sell below band")
    start, end = e["active_after_ms"], e["expire_at_ms"]
    if not start <= now_ms < end:
        raise ValueError("not active")
    identity = f"{namespace}/{e['tape_order_id']}/{start}"
    key = hashlib.sha256(identity.encode()).hexdigest()[:28]
    params = dict(
        symbol="SOXLUSDT",
        side=e["side"].upper(),
        positionSide="BOTH",
        type="LIMIT",
        quantity=format(q, "f"),
        price=format(px, "f"),
        newClientOrderId="dm686-" + key,
        timeInForce="GTX" if e.get("execution", "passive") == "passive" else "GTC",
        reduceOnly="true" if reducing else "false",
    )
    return Instruction(params, start, end, reducing)


def cancel_first(events):
    """Only reorder a single complete strategy decision. Actual dispatch requires
    confirmed cancels and a fresh position read before calling translate.
    No execution, rejection, or acknowledgment may be crossed."""
    events = list(events)
    if not events:
        return []
    if len({(e["timestamp"], e["symbol"]) for e in events}) != 1:
        raise ValueError("mixed clock or symbol")
    new = []
    cancels = []
    for e in events:
        if e["event_type"] == "tape_order_cancelled" and e["reason"] == "strategy":
            cancels.append(e)
        elif e["event_type"] == "tape_order_submitted":
            new.append(e)
        else:
            raise ValueError("not a strategy decision")
    if {e["tape_order_id"] for e in cancels} & {e["tape_order_id"] for e in new}:
        raise ValueError("ambiguous cancellation")
    return cancels + new

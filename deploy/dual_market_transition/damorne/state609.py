"""Translate reconciled one-way SOXL fills into v609 native callbacks."""

from decimal import Decimal as D
import json
import pandas as pd
from .stream609 import KEY
from .executor import SYMBOL, FUTURES_CAP
from .margin import amount


def history(db):
    size = D(0)
    callbacks = []
    net = D(0)
    last_time = 0
    for tid, raw, decision in db.execute(
        "SELECT e.tid,e.payload,i.decision FROM executions e JOIN intents i ON e.client=i.id ORDER BY e.tid"
    ):
        row, q = json.loads(raw), json.loads(decision)
        if (
            row["id"] != tid
            or row["symbol"] != SYMBOL
            or q["symbol"] != SYMBOL
            or q["side"] not in ("BUY", "SELL")
            or row["time"] < last_time
            or row["commissionAsset"] != "USDT"
        ):
            raise ValueError("invalid receipt history")
        last_time = row["time"]
        delta = amount(row["qty"]) * (1 if q["side"] == "BUY" else -1)
        price = amount(row["price"])
        if not delta or not price:
            raise ValueError("empty fill")
        after = size + delta
        if size * after < 0:
            raise ValueError("crossed flat")
        action = (
            "open"
            if not size
            else "close"
            if not after
            else "increase"
            if size * delta > 0
            else "reduce"
        )
        if q["reduceOnly"] != ("true" if action in ("close", "reduce") else "false"):
            raise ValueError("wrong fill intent")
        net += D(row["realizedPnl"]) - amount(row["commission"])
        if not net.is_finite():
            raise ValueError("invalid pnl")
        callbacks.append(
            (
                tid,
                last_time,
                dict(
                    position_side="LONG" if (size or after) > 0 else "SHORT",
                    signed_quantity=float(delta),
                    execution_price=float(price),
                    action=action,
                ),
            )
        )
        size = after
    if db.execute("SELECT COUNT(*) FROM executions").fetchone()[0] != len(callbacks):
        raise ValueError("orphan fill")
    return size, net, callbacks


def native_state(executor, risk, orders, mark, free, funding, previous_id):
    book = executor.book
    if (
        book.unresolved()
        or book.db.execute("SELECT 1 FROM intents WHERE state='uncertain'").fetchone()
    ):
        raise ValueError("unconfirmed receipt")
    size, net, callbacks = history(book.db)
    if size != executor.position() or (
        previous_id is not None and previous_id not in {f[0] for f in callbacks}
    ):
        raise ValueError("journal mismatch")
    positions = {}
    entry_times = {}
    used = D(0)
    if risk:
        (item,) = risk
        if (
            item["symbol"] != SYMBOL
            or item["positionSide"] != "BOTH"
            or D(item["positionAmt"]) != size
        ):
            raise ValueError("unowned position")
        used = amount(item["positionInitialMargin"])
        if size:
            price = amount(item["entryPrice"])
            if not price or not used:
                raise ValueError("invalid position")
            side = "LONG" if size > 0 else "SHORT"
            positions[side] = dict(size=float(abs(size)), entry_price=float(price))
            # The opening fill of the current continuous position is the native
            # campaign clock. Partial fills and later adds/reductions do not
            # reset it. Reconstruct from the full journal (not callbacks after
            # previous_id), including after process restart.
            opened = next(
                (
                    at
                    for _, at, f in reversed(callbacks)
                    if f["action"] == "open" and f["position_side"] == side
                ),
                None,
            )
            if opened is None:
                raise ValueError("missing opening receipt")
            entry_times[side] = pd.Timestamp(opened, unit="ms")
            net += D(item["unRealizedProfit"])
    elif size:
        raise ValueError("missing position")
    open_ids = {
        k
        for (k,) in book.db.execute(
            "SELECT id FROM intents WHERE state IN ('NEW','PARTIALLY_FILLED')"
        )
    }
    if len(orders) != len(open_ids) or {o["clientOrderId"] for o in orders} != open_ids:
        raise ValueError("foreign order")
    pending = {}
    reductions = {}
    groups = {}
    for o in orders:
        key = o["clientOrderId"]
        q, _, _ = book._intent(key)
        if (
            o["symbol"] != SYMBOL
            or o["side"] != q["side"]
            or D(o["price"]) != D(q["price"])
            or D(o["origQty"]) != D(q["quantity"])
        ):
            raise ValueError("working order mismatch")
        filled = sum((f.quantity for f in book.fills(key).values()), D(0))
        if filled != D(o["executedQty"]):
            raise ValueError("partial fill race")
        left = amount(D(o["origQty"]) - filled)
        reducing = q["reduceOnly"] == "true"
        if o["reduceOnly"] is not reducing or not left:
            raise ValueError("invalid pending order")
        side = "LONG" if (q["side"] == "BUY") != reducing else "SHORT"
        if size and side not in positions:
            raise ValueError("opposite side")
        groups.setdefault(side, []).append((D(q["price"]), left, reducing))
    if len(groups) > 1:
        raise ValueError("two-way order")
    for side, legs in groups.items():
        legs.sort(reverse=True)
        if len(legs) > 1:
            if (
                side != "SHORT"
                or len(legs) != 2
                or not all(l[2] for l in legs)
                or sum(l[1] for l in legs) > abs(size)
            ):
                raise ValueError("invalid group")
            reductions[side] = dict(
                limit_price=float(legs[1][0]), reduce_quantity=float(legs[1][1])
            )
        price, left, reduce = legs[0]
        target = amount(abs(size) + (-left if reduce else left))
        pending[side] = dict(target_quantity=float(target), limit_price=float(price))
    equity = min(FUTURES_CAP, amount(FUTURES_CAP + net + D(str(funding))))
    if not amount(mark):
        raise ValueError("missing mark")
    state = dict(
        positions={KEY: positions},
        position_entry_times={KEY: entry_times},
        pending_orders={KEY: pending},
        pending_reductions={KEY: reductions},
        equity=float(equity),
        available_cash=float(min(amount(free), max(D(0), equity - used))),
        previous_mark_closes={KEY: float(mark)},
    )
    return state, [f for f in callbacks if previous_id is None or f[0] > previous_id]


def account_state(executor, binding, mark, since, previous_id, funding):
    from .feedback import refresh_owned, scoped

    if executor.venue.scope != binding.settings.scope or not binding.stable():
        raise ValueError("account switched")
    refresh_owned(executor, since)

    def read(path):
        return scoped(executor.venue.request("GET", path, dict(symbol=SYMBOL)), SYMBOL)

    if read("/fapi/v1/openAlgoOrders"):
        raise ValueError("unowned conditional exposure")
    orders = read("/fapi/v1/openOrders")
    risk = read("/fapi/v3/positionRisk")
    if binding.settings.config()[0] != "ISOLATED":
        raise ValueError("not isolated")
    state, callbacks = native_state(
        executor, risk, orders, mark, binding.available(), funding, previous_id
    )
    if not binding.stable():
        raise ValueError("worker changed")
    return state, callbacks


def spot_state(executor, since):
    from .feedback import refresh_owned, scoped
    from .spot import PAIR
    from .executor import SPOT_RESERVED

    owned, spent = refresh_owned(executor, since)
    account = executor.venue.request("GET", "/api/v3/account", {"omitZeroBalances": "true"})
    if account["canTrade"] is not True:
        raise ValueError("spot not enabled")
    balances = {r["asset"]: r for r in account["balances"]}
    base = balances.get("SOXLB", dict(free="0", locked="0"))
    if amount(base["free"]) + amount(base["locked"]) != owned:
        raise ValueError("foreign SOXLB inventory")
    orders = scoped(executor.venue.request("GET", "/api/v3/openOrders", dict(symbol=PAIR)), PAIR)
    local = {k for (k,) in executor.db.execute("SELECT id FROM spot WHERE terminal=0")}
    if {o["clientOrderId"] for o in orders} != local or len(orders) != len(local):
        raise ValueError("unknown spot orders")
    cash = amount(balances["USDT"]["free"])
    return dict(
        free_cash=min(cash, max(D(0), SPOT_RESERVED - max(D(0), spent))),
        free_base=amount(base["free"]),
        working=bool(local),
    )

"""In-memory wrapper for the native v609 SignalEngine. No callbacks from leader orders."""

from copy import deepcopy
import pandas as pd
from .native609 import SignalEngine, KEY, FRAMES

# Only derived market data is refreshed. Never replace pending execution state or leverage.
FIELDS = {
    "SHORT": "daily_low minute_low last_trade_close minutes market confirm spreads prices depth events vol width observed allowed",
    "LONG": "prices on width snap up down returns day_width starts bearish pulses ranges seed long_seed",
}


class Stream:
    def __init__(self, start_ms):
        self.start = start_ms
        self.last = start_ms - 1
        self.engine = None
        self.failed = False

    def ingest(self, bars, frames, asof):
        if self.failed or asof <= self.last or asof < self.start or asof % 1000:
            raise ValueError("unusable clock")
        minute = asof // 60000 * 60000
        times = bars.index.as_unit("ms").asi8
        if (
            len(times) < 2881
            or times[-1] + 60000 != minute
            or not ((times[1:] - times[:-1]) == 60000).all()
        ):
            raise ValueError("incomplete or future bars")
        for name, x in frames.items():
            if name in ("bullish", "bearish"):
                idx = x.index
            elif name in ("gap", "trial_market"):
                idx = x.sent
            else:
                idx = x.t
            if len(idx) and (
                idx.max() > asof or not idx.is_unique or not idx.is_monotonic_increasing
            ):
                raise ValueError("invalid " + name)
        if minute not in frames["bullish"].index or minute not in frames["bearish"].index:
            raise ValueError("stale regime")
        fresh = SignalEngine()
        token = FRAMES.set(
            dict(frames, start_ms=self.start, until_ms=pd.Timestamp.max.value // 1000000)
        )
        try:
            fresh.generate({KEY: bars})
        finally:
            FRAMES.reset(token)
        if self.engine is None:
            self.engine = fresh
        else:
            for side, names in FIELDS.items():
                for name in names.split():
                    setattr(self.engine.books[side], name, getattr(fresh.books[side], name))
        self.asof = asof

    def decide(self, ts, state, fills=()):
        if self.failed or ts != self.asof or ts <= self.last:
            raise ValueError("invalid clock or retry")
        t = pd.Timestamp(ts, unit="ms")
        # Any interrupted decision requires deterministic restart and external reconciliation.
        self.failed = True
        if fills:
            changes = self.engine.select_hedge_tape_orders({}, deepcopy(state), t, list(fills))
        else:
            if ts not in self.engine.hedge_tape_decision_clocks(t.floor("min")):
                raise ValueError("not a native decision time")
            changes = self.engine.select_hedge_tape_clock_orders({}, deepcopy(state), t)
        self.last = ts
        self.failed = False
        return changes

    def instruction(self, side, order, state, decision_id):
        if side not in ("LONG", "SHORT") or not order or "primary" in order:
            raise ValueError("use separate cancellation and grouped-order handling")
        from decimal import Decimal as D

        pos = state["positions"].get(KEY, {}).get(side, {})
        delta = D(str(order["target_quantity"])) - D(str(pos.get("size", 0)))
        if not delta:
            raise ValueError("no change")
        active = self.last + order["delay_ms"]
        return dict(
            symbol=KEY,
            event_type="tape_order_submitted",
            position_side=side,
            side="buy" if (delta > 0) == (side == "LONG") else "sell",
            limit_price=order["limit_price"],
            quantity=str(abs(delta)),
            tape_order_id=decision_id,
            execution=order.get("execution", "passive"),
            active_after_ms=active,
            expire_at_ms=self.last + order["ttl_ms"],
            entry_leverage=self.engine.limits[side] if delta > 0 else None,
        )

    def split_exit(self, order, state, decision_id):
        """Translate the frozen two-price SHORT exit after all prior cancels settle."""
        from .oneway_orders import grid

        if set(order) != {"primary", "resting_reduction"} or type(decision_id) is not int:
            raise ValueError("invalid exit group")
        for name in ("pending_orders", "pending_reductions"):
            if state[name].get(KEY, {}).get("SHORT"):
                raise ValueError("cancel and reconcile before replanning")
        a, b = order["primary"], order["resting_reduction"]
        held = grid(state["positions"][KEY]["SHORT"]["size"])
        if b is None:
            raise ValueError("requires post-cancel decision")
        left = grid(b["reduce_quantity"])
        if (
            not left < held
            or grid(a["target_quantity"]) != left
            or a["execution"] != "passive"
            or grid(a["limit_price"]) < grid(b["limit_price"])
            or a["delay_ms"] != b["delay_ms"]
            or a["ttl_ms"] != b["ttl_ms"]
            or not 0 <= a["delay_ms"] < a["ttl_ms"]
        ):
            raise ValueError("inconsistent split")
        primary = self.instruction("SHORT", a, state, f"{decision_id}/primary")
        resting = dict(
            primary,
            quantity=str(left),
            limit_price=b["limit_price"],
            tape_order_id=f"{decision_id}/resting",
        )
        return primary, resting

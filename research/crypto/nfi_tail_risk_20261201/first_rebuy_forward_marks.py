"""Freeze paper-wallet inventory before a five-minute mark becomes available."""

from dataclasses import dataclass
from math import fsum, isclose, isfinite

import pandas as pd

from research.crypto.nfi80_capacity_20261109.observer import order_value


STEP = pd.Timedelta(minutes=5)


def utc_clock(value):
    clock = pd.Timestamp(value)
    if pd.isna(clock) or clock.tzinfo is None:
        raise ValueError("A paper observation requires a timezone-aware clock")
    return clock.tz_convert("UTC")


@dataclass(frozen=True)
class SettledFill:
    ft_order_side: str
    filled: float
    safe_price: float
    ft_is_open: bool = False


@dataclass(frozen=True)
class PaperInventory:
    trade_id: int
    pair: str
    opened: pd.Timestamp
    is_short: bool
    entry_side: str
    amount: float
    fee_open: float
    fee_close: float
    funding_fees: float
    orders: tuple[SettledFill, ...]

    @property
    def key(self):
        return self.trade_id, self.pair, self.opened


@dataclass(frozen=True)
class WalletBasis:
    clock: pd.Timestamp
    settled_usdt: float
    inventory: tuple[PaperInventory, ...]


@dataclass(frozen=True)
class WalletMark:
    clock: pd.Timestamp
    marked_equity_usdt: float
    positions: tuple[tuple[PaperInventory, float], ...]


def freeze_inventory(position, clock):
    entries = position.select_filled_orders(position.entry_side)
    if not entries:
        if position.amount or any(o.filled for o in position.orders):
            raise ValueError(f"Paper position lacks a settled opening: {position.pair}")
        return None
    first = utc_clock(entries[0].order_filled_utc)
    if first >= clock:
        raise ValueError(
            f"Paper observation includes a fill at or after its bucket: {position.pair}"
        )
    grouped = []
    for order in position.orders:
        if not order.filled:
            continue
        stamp = utc_clock(order.order_filled_utc)
        if order.ft_is_open or stamp >= clock:
            raise ValueError(f"Paper mark has unsettled or same-clock inventory: {position.pair}")
        if not all(isfinite(number) and number > 0 for number in (order.filled, order.safe_price)):
            raise ValueError(f"Invalid settled order: {position.pair}")
        grouped.append(SettledFill(order.ft_order_side, order.filled, order.safe_price))
    held = fsum(o.filled if o.ft_order_side == position.entry_side else -o.filled for o in grouped)
    if not isclose(held, position.amount, abs_tol=1e-9, rel_tol=1e-12) or held <= 0:
        raise ValueError(
            f"Native paper inventory differs from the settled order ledger: {position.pair}"
        )
    fees = position.fee_open, position.fee_close
    funding = position.funding_fees or 0.0
    if not isfinite(funding) or not all(isfinite(fee) and fee >= 0 for fee in fees):
        raise ValueError(f"Invalid paper fee or funding data: {position.pair}")
    return PaperInventory(
        position.id,
        position.pair,
        first,
        position.is_short,
        position.entry_side,
        position.amount,
        *fees,
        funding,
        tuple(grouped),
    )


def capture_wallet(clock, starting_usdt, settled_profit, positions):
    """Capture native cash and inventory settled strictly before the supplied bucket."""
    bucket = utc_clock(clock)
    if bucket != bucket.floor(STEP):
        raise ValueError("A paper wallet basis requires an aligned five-minute clock")
    settled = fsum((starting_usdt, settled_profit))
    if starting_usdt <= 0 or not isfinite(settled):
        raise ValueError("Invalid paper wallet capital or realized profit")
    inventory = tuple(item for p in positions if (item := freeze_inventory(p, bucket)) is not None)
    if len({item.key for item in inventory}) != len(inventory):
        raise ValueError("A paper position occurred more than once")
    return WalletBasis(bucket, settled, inventory)


def price_at_completed_open(frame, clock):
    """Return the exact mark candle open for a clock, with no nearest-bar fallback."""
    if frame.empty:
        return None
    selected = frame.loc[frame["date"] == clock, "open"]
    if len(selected) == 0:
        return None
    if len(selected) != 1:
        raise ValueError("Paper mark cache contains duplicate bars at the requested clock")
    price = float(selected.iloc[0])
    if not isfinite(price) or price <= 0:
        raise ValueError("Invalid public mark candle open")
    return price


def mark_prior_wallet(basis, decision, marks):
    """Value a saved basis after the corresponding public mark candle closed."""
    clock = utc_clock(decision)
    if clock.floor(STEP) - STEP != basis.clock:
        raise ValueError("Paper risk may only use the immediately preceding five-minute basis")
    valued = []
    for item in basis.inventory:
        price = marks(item.pair, basis.clock)
        if price is None:
            return None
        if not isfinite(price) or price <= 0:
            raise ValueError(f"Invalid paper mark for {item.pair}")
        valued.append((item, order_value(item, price)))
    net = fsum([basis.settled_usdt, *(value for _, value in valued)])
    if not isfinite(net) or net <= 0:
        raise ValueError("Invalid marked paper account equity")
    return WalletMark(basis.clock, net, tuple(valued))


def assess_repeated_add(trade, decision, previous, entry_mark, fraction):
    """Apply the frozen allowance after prior-clock marks have been independently observed."""
    if not isfinite(fraction) or not 0 < fraction < 1:
        raise ValueError("Invalid original loss-budget fraction")
    clock = utc_clock(decision).floor(STEP)
    if trade.is_short:
        return True, None
    entries = [
        entry
        for entry in trade.select_filled_orders(trade.entry_side)
        if utc_clock(entry.order_filled_utc) < clock
    ]
    if len(entries) < 2:
        return True, None
    opened = utc_clock(entries[0].order_filled_utc)
    if opened >= clock - STEP:
        return True, None
    if (
        previous is None
        or previous.clock != clock - STEP
        or entry_mark is None
        or entry_mark.clock != opened.floor(STEP) - STEP
    ):
        return False, "missing_causal_mark"
    position = next(
        (net for item, net in previous.positions if item.key == (trade.id, trade.pair, opened)),
        None,
    )
    if position is None:
        return False, "missing_prior_inventory"
    if position <= -fraction * entry_mark.marked_equity_usdt:
        return False, "repeated_add_loss_budget"
    return True, None

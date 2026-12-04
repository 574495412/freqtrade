"""Enforce the original long position size after the third native reduction."""

from decimal import Decimal

import pandas as pd


def tag_of(order):
    return (order.ft_order_tag or "").partition(" ")[0]


class PostDeriskCap:
    def __init__(self, account):
        if account.config["runmode"].value != "backtest" or account.config["dry_run"] is not True:
            raise ValueError("This native validation binding requires offline backtesting")
        self.original = account.validate_order_amount
        self.decisions = []
        account.validate_order_amount = self.validate

    def validate(self, pair, current_time, amount, price, trade, is_exit):
        if not self.original(pair, current_time, amount, price, trade, is_exit):
            return False
        if is_exit or trade is None or trade.is_short:
            return True
        clock = pd.Timestamp(current_time)
        cap = [o for o in trade.select_filled_orders(trade.exit_side)
               if tag_of(o) == "derisk_level_3" and o.order_filled_utc is not None
               and pd.Timestamp(o.order_filled_utc) < clock]
        if not cap:
            return True
        first = trade.select_filled_orders(trade.entry_side)[0]
        first_qty = Decimal(str(first.safe_filled))
        held = Decimal(str(trade.amount))
        requested = Decimal(str(amount))
        pending = sum((Decimal(str(o.safe_remaining)) for o in trade.open_orders
                       if o.ft_order_side == trade.entry_side), Decimal(0))
        if not (first_qty > 0 and held > 0 and requested > 0 and pending >= 0):
            raise ValueError("Invalid settled or pending inventory in the native order path")
        admitted = held + pending + requested <= first_qty
        self.decisions.append({
            "pair": pair, "first_fill": first.order_filled_utc.isoformat(),
            "first_derisk3_fill": cap[0].order_filled_utc.isoformat(), "time": clock.isoformat(),
            "first_quantity": str(first_qty), "held_quantity": str(held),
            "pending_quantity": str(pending), "requested_quantity": str(requested),
            "admitted": admitted,
        })
        return admitted

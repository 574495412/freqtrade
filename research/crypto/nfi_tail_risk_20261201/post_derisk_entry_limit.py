"""Keep a long at or below its original size after V4's third filled reduction."""

from decimal import Decimal

from .native_v4_post_derisk_cap import tag_of


class PostDeriskEntryLimit:
    def confirm_position_increase(self, trade, amount, current_time, **kwargs):
        if not super().confirm_position_increase(trade, amount, current_time, **kwargs):
            return False
        if trade.is_short:
            return True

        reductions = [
            order
            for order in trade.select_filled_orders(trade.exit_side)
            if tag_of(order) == "derisk_level_3"
        ]
        if not reductions:
            return True
        if any(
            o.order_filled_utc is None or o.order_filled_utc >= current_time for o in reductions
        ):
            return False

        entries = trade.select_filled_orders(trade.entry_side)
        if not entries or any(o.order_filled_utc is None for o in entries):
            return False
        first = min(entries, key=lambda order: order.order_filled_utc)
        limit = Decimal(str(first.safe_filled))
        held = Decimal(str(trade.amount))
        requested = Decimal(str(amount))

        # Native trade.amount excludes open orders, including their partial fills.
        pending = Decimal(0)
        for order in trade.open_orders:
            if order.ft_order_side != trade.entry_side:
                continue
            total, filled, remaining = (
                Decimal(str(value))
                for value in (order.safe_amount, order.safe_filled, order.safe_remaining)
            )
            if not all(value.is_finite() and value >= 0 for value in (total, filled, remaining)):
                return False
            pending += max(total, filled + remaining)

        return (
            all(value.is_finite() and value > 0 for value in (limit, held, requested))
            and held + pending + requested <= limit
        )

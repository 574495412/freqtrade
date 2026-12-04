"""Fit an otherwise eligible first V4 long rebuy to the native collateral limit."""

from math import isclose, isfinite


class FirstRebuyPartial:
    def __init__(self, account):
        (strategy,) = account.strategylist
        if (
            account.config["runmode"].value != "backtest"
            or account.config["dry_run"] is not True
            or not strategy.is_futures_mode
            or strategy.system_name_use != strategy.system_v4_name
            or strategy.system_v4_rebuy_mode_stakes_futures[0] != 1.0
        ):
            raise ValueError("Expected the frozen V4 futures replay and first-rebuy multiplier")
        self.strategy = strategy
        self.native = strategy.long_rebuy_adjust_trade_position_v4
        self.requests = []
        strategy.long_rebuy_adjust_trade_position_v4 = self.adjust

    def adjust(
        self,
        trade,
        enter_tags,
        current_time,
        current_rate,
        current_profit,
        min_stake,
        max_stake,
        current_entry_rate,
        current_exit_rate,
        current_entry_profit,
        current_exit_profit,
        **kwargs,
    ):
        before_limit = trade, enter_tags, current_time, current_rate, current_profit, min_stake
        after_limit = (
            current_entry_rate,
            current_exit_rate,
            current_entry_profit,
            current_exit_profit,
        )
        result = self.native(*before_limit, max_stake, *after_limit, **kwargs)
        if result is not None or trade.is_short or trade.has_open_orders:
            return result
        entries = trade.select_filled_orders(trade.entry_side)
        if len(entries) != 1 or trade.select_filled_orders(trade.exit_side):
            return result
        first = entries[0]
        if first.order_filled_utc is None or first.order_filled_utc >= current_time:
            return result
        first_margin = first.safe_filled * first.safe_price / trade.leverage
        buffered_minimum = 1.5 * self.strategy.correct_min_stake(min_stake, trade.leverage)
        if not all(isfinite(n) and n > 0 for n in (first_margin, buffered_minimum, max_stake)):
            return result
        full_margin = max(first_margin, buffered_minimum)
        if not buffered_minimum <= max_stake < full_margin:
            return result

        # Ask the native callback whether collateral is the only missing condition.
        # The callback's full-size amount is used as evidence and never submitted.
        eligible = self.native(*before_limit, full_margin, *after_limit, **kwargs)
        if (
            not isinstance(eligible, tuple)
            or eligible[1] != "r"
            or not isclose(eligible[0], full_margin, abs_tol=1e-9, rel_tol=0)
        ):
            return result
        self.requests.append(
            {
                "pair": trade.pair,
                "opened": first.order_filled_utc.isoformat(),
                "clock": current_time.isoformat(),
                "full_margin_usdt": full_margin,
                "first_margin_usdt": first_margin,
                "native_limit_usdt": max_stake,
                "buffered_minimum_usdt": buffered_minimum,
                "clipped_margin_usdt": max_stake,
            }
        )
        return max_stake, "r"

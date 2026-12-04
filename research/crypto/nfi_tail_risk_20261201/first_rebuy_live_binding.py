"""Bind the frozen first-rebuy sizing rule to a live NFI strategy instance."""

import logging
from contextvars import ContextVar
from threading import get_ident

from freqtrade.enums import MarginMode, RunMode, TradingMode

from .native_v4_first_rebuy_partial import FirstRebuyPartial


class LiveFirstRebuyPartial(FirstRebuyPartial):
    def __init__(self, strategy):
        config = strategy.config
        if (
            config["dry_run"] is not False
            or config["runmode"] != RunMode.LIVE
            or config["trading_mode"] != TradingMode.FUTURES
            or config["margin_mode"] != MarginMode.ISOLATED
            or config["stake_currency"] != "USDT"
            or config["max_open_trades"] != 14
            or not strategy.is_futures_mode
            or strategy.system_name_use != strategy.system_v4_name
            or strategy.system_v4_rebuy_mode_stakes_futures[0] != 1.0
        ):
            raise ValueError("Expected the live 14-slot V4 USDT isolated futures contract")
        self.strategy = strategy
        self.requests = []
        self._real_stake = ContextVar("live_first_rebuy_max_stake")
        self._native_rebuy = strategy.long_rebuy_adjust_trade_position_v4
        self.native = self._invoke_native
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
        token = self._real_stake.set(max_stake)
        try:
            return super().adjust(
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
            )
        finally:
            self._real_stake.reset(token)

    def _invoke_native(
        self,
        trade,
        enter_tags,
        current_time,
        current_rate,
        current_profit,
        min_stake,
        max_stake,
        *rates,
        **kwargs,
    ):
        args = trade, enter_tags, current_time, current_rate, current_profit, min_stake, max_stake
        if not max_stake > self._real_stake.get():
            return self._native_rebuy(*args, *rates, **kwargs)

        # The larger stake only checks signal eligibility. Native logging and RPC messages
        # must correspond to real stake proposals, not to this second callback invocation.
        logger = logging.getLogger(self._native_rebuy.__module__)
        thread = get_ident()
        function = self._native_rebuy.__name__

        def keep_record(record):
            return record.thread != thread or record.funcName != function

        logger.addFilter(keep_record)
        try:
            with self.strategy.dp.suppress_strategy_messages():
                return self._native_rebuy(*args, *rates, **kwargs)
        finally:
            logger.removeFilter(keep_record)

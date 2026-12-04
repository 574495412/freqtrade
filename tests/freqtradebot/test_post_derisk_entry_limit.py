from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from ccxt import TICK_SIZE

from freqtrade.enums import TradingMode
from freqtrade.exchange import Exchange
from freqtrade.freqtradebot import FreqtradeBot
from freqtrade.strategy.interface import IStrategy
from research.crypto.nfi_tail_risk_20261201.post_derisk_entry_limit import PostDeriskEntryLimit


class StrategyDefaults:
    confirm_position_increase = IStrategy.confirm_position_increase


class CappedStrategy(PostDeriskEntryLimit, StrategyDefaults):
    order_time_in_force = {"entry": "GTC"}
    order_types = {"entry": "limit"}


class OrderSubmissionReached(Exception):
    pass


@pytest.mark.parametrize(
    ("requested", "partially_filled", "mode", "admitted"),
    [
        (4.09, False, "pos_adjust", True),  # Exactly 10 after venue rounding.
        (4.10, False, "pos_adjust", False),
        (2.00, True, "pos_adjust", False),  # Reserve the whole open order.
        (4.10, False, "replace", False),
    ],
)
def test_cap_is_applied_before_order_submission_or_replacement(
    requested, partially_filled, mode, admitted
):
    earlier = datetime.now(UTC) - timedelta(minutes=5)
    first = SimpleNamespace(safe_filled=10.0, order_filled_utc=earlier - timedelta(minutes=5))
    reduction = SimpleNamespace(ft_order_tag="derisk_level_3", order_filled_utc=earlier)
    orders = [SimpleNamespace(ft_order_side="buy", safe_amount=4, safe_filled=3, safe_remaining=1)]
    trade = SimpleNamespace(
        pair="ADA/USDT:USDT",
        amount=6.0,
        is_short=False,
        entry_side="buy",
        exit_side="sell",
        open_orders=orders if partially_filled else [],
        select_filled_orders=lambda side: [first] if side == "buy" else [reduction],
    )

    exchange = object.__new__(Exchange)
    exchange.trading_mode = TradingMode.FUTURES
    exchange._markets = {trade.pair: {"contractSize": 0.5, "precision": {"amount": 0.2}}}
    exchange._api = SimpleNamespace(precisionMode=TICK_SIZE)
    exchange.create_order = Mock(side_effect=OrderSubmissionReached)
    exchange.close = Mock()
    bot = object.__new__(FreqtradeBot)
    bot.strategy = CappedStrategy()
    bot.exchange = exchange
    bot.get_valid_enter_price_and_stake = Mock(return_value=(2.0, requested * 2, 1.0))
    bot.handle_similar_open_order = Mock(return_value=False)

    def submit():
        return bot.execute_entry(trade.pair, requested * 2, price=1.0, trade=trade, mode=mode)

    if admitted:
        with pytest.raises(OrderSubmissionReached):
            submit()
        bot.handle_similar_open_order.assert_called_once()
        exchange.create_order.assert_called_once()
    else:
        assert submit() is False
        bot.handle_similar_open_order.assert_not_called()
        exchange.create_order.assert_not_called()

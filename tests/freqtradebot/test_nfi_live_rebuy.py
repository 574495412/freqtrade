import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from pandas import DataFrame

from deploy.nfi80_flatboost.strategy.NFIFlatTopBoostPaper import NostalgiaForInfinityX8
from freqtrade.data.dataprovider import DataProvider
from freqtrade.enums import MarginMode, RunMode, TradingMode
from research.crypto.nfi_tail_risk_20261201.first_rebuy_live_binding import LiveFirstRebuyPartial


class RebuyFixture:
    long_rebuy_adjust_trade_position_v4 = NostalgiaForInfinityX8.long_rebuy_adjust_trade_position_v4
    is_futures_mode = True
    system_name_use = system_v4_name = "v4"
    system_v4_rebuy_mode_stakes_futures = [1.0]
    system_v4_rebuy_mode_thresholds_futures = [-0.1]
    derisk_enable = False
    timeframe = "5m"

    def __init__(self, config):
        self.config = config
        self.dp = DataProvider(config, None)

    def correct_min_stake(self, min_stake, leverage):
        return min_stake

    def profit_or_order_snapshot(self, trade, current_time, exit_rate):
        return trade.orders, trade.orders, [], (-10, -0.5, -0.5, -0.5)

    def is_backtest_mode(self):
        return False

    def notification_msg(self, action, **values):
        return f"{action} {values['stake_amount']}"


def test_shadow_rebuy_produces_neither_a_notification_nor_live_stake_log(default_conf, caplog):
    config = {
        **default_conf,
        "dry_run": False,
        "runmode": RunMode.LIVE,
        "trading_mode": TradingMode.FUTURES,
        "margin_mode": MarginMode.ISOLATED,
        "stake_currency": "USDT",
        "max_open_trades": 14,
        "exit_pricing": {"price_side": "bid"},
    }
    strategy = RebuyFixture(config)
    strategy.dp.ticker = lambda _: {"bid": 1.0, "ask": 1.01}
    strategy.dp.get_analyzed_dataframe = lambda *_: (
        DataFrame(
            [
                {
                    "protections_long_global": True,
                    "RSI_3": 25,
                    "RSI_3_15m": 25,
                    "AROONU_14": 5,
                    "AROONU_14_15m": 5,
                    "close": 1.0,
                    "EMA_26": 2.0,
                }
            ]
        ),
        None,
    )
    binding = LiveFirstRebuyPartial(strategy)
    now = datetime.now(UTC)
    order = SimpleNamespace(
        safe_filled=10,
        safe_price=3.0,
        ft_order_side="buy",
        ft_order_tag="",
        order_filled_utc=now - timedelta(minutes=10),
    )
    trade = SimpleNamespace(
        pair="ADA/USDT:USDT",
        leverage=3.0,
        amount=10.0,
        is_short=False,
        has_open_orders=False,
        nr_of_successful_entries=1,
        nr_of_successful_exits=0,
        entry_side="buy",
        exit_side="sell",
        orders=[order],
        select_filled_orders=lambda side: [order] if side == "buy" else [],
    )
    caplog.set_level(logging.INFO)

    def native_adjust(max_stake):
        return strategy.long_rebuy_adjust_trade_position_v4(
            trade,
            ["r"],
            now,
            1.0,
            -0.5,
            2.0,
            max_stake,
            1.0,
            1.0,
            -0.5,
            -0.5,
        )

    assert native_adjust(8.0) == (8.0, "r")
    assert len(binding.requests) == 1
    assert not strategy.dp._msg_queue
    assert "Rebuy (r)" not in caplog.text

    assert native_adjust(12.0) == (10.0, "r")
    assert list(strategy.dp._msg_queue) == ["rebuy 10.0"]
    assert "Rebuy (r)" in caplog.text

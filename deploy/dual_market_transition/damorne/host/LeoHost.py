"""Non-trading strategy adapter. HYPE is owned only by the exchange grid worker."""

from freqtrade.strategy.interface import IStrategy


class LeoHost(IStrategy):
    timeframe = "5m"
    minimal_roi = {"0": 10.0}
    stoploss = -0.1
    position_adjustment_enable = False

    def populate_indicators(self, dataframe, metadata):
        return dataframe

    def populate_entry_trend(self, dataframe, metadata):
        dataframe["enter_long"] = dataframe["enter_short"] = 0
        return dataframe

    def populate_exit_trend(self, dataframe, metadata):
        dataframe["exit_long"] = dataframe["exit_short"] = 0
        return dataframe

    def confirm_trade_entry(self, *args, **kwargs):
        return False

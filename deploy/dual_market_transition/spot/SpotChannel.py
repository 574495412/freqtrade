"""Dry-run-only long-side check of the existing daily channel on one spot asset."""
from research.crypto.strategies.daily_donchian import Donchian20

class SpotChannel(Donchian20):
    can_short = False

    def bot_start(self, **kwargs):
        if self.config.get("dry_run") is not True or self.config.get("trading_mode") != "spot":
            raise ValueError("simulation only")
        if self.config["exchange"]["pair_whitelist"] != ["BTC/USDT"] or self.config["dry_run_wallet"] != 100:
            raise ValueError("unexpected simulation scope")

    def populate_entry_trend(self, dataframe, metadata):
        df = super().populate_entry_trend(dataframe, metadata)
        df['enter_short'] = 0
        return df

    def populate_exit_trend(self, dataframe, metadata):
        df = super().populate_exit_trend(dataframe, metadata)
        df['exit_short'] = 0
        return df

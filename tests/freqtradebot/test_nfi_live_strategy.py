from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from deploy.nfi80_rebuy_cap_paper.live_wallet_observer import account_scope
from deploy.nfi80_rebuy_cap_paper.strategy.NFIManualFlatBoostRebuyCap import (
    NFIManualFlatBoostRebuyCap,
)
from freqtrade.configuration import remove_exchange_credentials
from freqtrade.enums import MarginMode, RunMode, TradingMode
from freqtrade.persistence import Trade
from freqtrade.resolvers import StrategyResolver
from research.crypto.nfi_execution_parity_20261130.replay import save
from research.crypto.nfi_tail_risk_20261201.first_rebuy_forward_marks import STEP
from research.crypto.nfi_tail_risk_20261201.first_rebuy_live_feed import LiveWalletJournal
from research.crypto.nfi_tail_risk_20261201.first_rebuy_live_marks import (
    LiveCampaign,
    LiveWalletBasis,
)


@pytest.fixture
def resolved_tail_risk_strategy(default_conf, tmp_path, monkeypatch):
    strategy_path = Path(__file__).resolve().parents[2] / "deploy/nfi80_rebuy_cap_paper/strategy"
    config = {
        **default_conf,
        "user_data_dir": tmp_path,
        "strategy_path": str(strategy_path),
        "strategy": "NFIManualFlatBoostTailRisk",
        "dry_run": False,
        "runmode": RunMode.LIVE,
        "trading_mode": TradingMode.FUTURES,
        "margin_mode": MarginMode.ISOLATED,
        "max_open_trades": 14,
        "stake_amount": "unlimited",
        "stake_currency": "USDT",
    }
    config["exchange"] = {**config["exchange"], "name": "binance"}
    strategy = StrategyResolver.load_strategy(config)
    # The live account, pair selection and venue are exercised separately from this fixture.
    monkeypatch.setattr(NFIManualFlatBoostRebuyCap, "bot_start", lambda self: None)
    monkeypatch.setattr(NFIManualFlatBoostRebuyCap, "bot_loop_start", lambda *args: None)
    monkeypatch.setattr(NFIManualFlatBoostRebuyCap, "order_filled", lambda *args: None)
    strategy.is_futures_mode = True
    strategy.system_name_use = strategy.system_v4_name
    qualification = {
        "variant": "native_v4_first_rebuy_partial",
        "primary_passed": True,
        "stress_passed": True,
        "orders_enabled": False,
        "verified_historical_cases": {
            f"{phase}/{fee}bp": {} for phase in ("primary", "stress") for fee in (8, 15)
        },
        "use_after_derisk_guard": False,
        "loss_budget_fraction": 0.01,
        "native_v4_thresholds": {
            name: getattr(strategy, name)
            for name in dir(strategy)
            if name.startswith("system_v4_stop_threshold_")
        },
    }
    return strategy, qualification


def test_live_tail_risk_refuses_an_unattached_runtime(resolved_tail_risk_strategy):
    strategy, qualification = resolved_tail_risk_strategy
    with pytest.raises(ValueError, match="No verified risk inputs"):
        strategy.bot_start()
    qualification["verified_historical_cases"].pop("stress/15bp")
    with pytest.raises(ValueError, match="qualified history"):
        strategy.attach_verified_risk_inputs(qualification, lambda _: None)


def test_live_startup_awaits_wallet_mark_before_allowing_exposure(
    resolved_tail_risk_strategy, monkeypatch, tmp_path
):
    strategy, qualification = resolved_tail_risk_strategy
    clock = pd.Timestamp("2026-12-04T02:40:00Z")

    class NativeClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (clock + STEP).to_pydatetime()

    monkeypatch.setitem(strategy._attach_configured_journal.__globals__, "datetime", NativeClock)
    location = tmp_path / "live-wallet"
    location.mkdir(mode=0o700)
    strategy.config["exchange"]["key"] = "fixture-key"
    scope = account_scope(strategy.config)
    remove_exchange_credentials(strategy.config["exchange"], True)
    strategy.dp = SimpleNamespace()
    strategy.config["nfi_live_risk"] = {
        "historical_qualification": save(tmp_path / "qualified.json", qualification),
        "journal_dir": str(location),
        "account_scope": scope,
    }
    monkeypatch.setattr(NFIManualFlatBoostRebuyCap, "confirm_trade_entry", lambda *args: True)
    monkeypatch.setattr(Trade, "get_trades_proxy", lambda **_: [])
    strategy.bot_start()
    now = clock + STEP
    order = ("ADA/USDT:USDT", "limit", 2, 1, "GTC", now, None, "long")
    assert not strategy.confirm_trade_entry(*order)
    assert not strategy.confirm_position_increase(SimpleNamespace(is_short=True), 2, now)
    journal = LiveWalletJournal(location, scope)
    journal.publish(LiveWalletBasis(clock, Decimal(1000), ()))

    strategy.bot_loop_start(now)
    assert strategy.system_v4_stops_enable is True
    assert strategy.confirm_trade_entry(*order)
    assert strategy._current_mark.marked_equity_usdt == 1000


def test_live_strategy_routes_stops_clipping_and_both_entry_guards(
    resolved_tail_risk_strategy, monkeypatch, tmp_path
):
    strategy, qualification = resolved_tail_risk_strategy
    marks = {}
    open_trades = []
    monkeypatch.setattr(Trade, "get_trades_proxy", lambda **_: open_trades)
    strategy.dp = SimpleNamespace(
        ohlcv=lambda *_, **__: pd.DataFrame({"date": list(marks), "open": list(marks.values())})
    )
    journal = LiveWalletJournal(tmp_path, "futures-test-account")
    strategy.attach_verified_risk_inputs(qualification, journal)
    strategy.bot_start()
    assert strategy.system_v4_stops_enable is True
    assert strategy.version().endswith("-native_v4_first_rebuy_partial")
    assert strategy.long_rebuy_adjust_trade_position_v4 == strategy._live_rebuy.adjust
    persisted = {}
    opened = pd.Timestamp("2026-11-12T00:05:00Z")
    buy0 = SimpleNamespace(order_filled_utc=opened, ft_order_side="buy", safe_filled=10)
    buy1 = SimpleNamespace(order_filled_utc=opened + STEP, ft_order_side="buy", safe_filled=2)
    entries = [buy0]
    exits = []
    trade = SimpleNamespace(
        id=1,
        pair="ADA/USDT:USDT",
        is_short=False,
        entry_side="buy",
        exit_side="sell",
        amount=8,
        open_orders=[],
        select_filled_orders=lambda side: entries if side == "buy" else exits,
        get_custom_data=persisted.get,
        set_custom_data=persisted.__setitem__,
    )
    journal.publish(LiveWalletBasis(opened - STEP, Decimal(1000), ()))
    strategy.bot_loop_start(opened)
    strategy.order_filled(trade.pair, trade, buy0, opened)
    assert len(persisted) == 1
    entries.append(buy1)

    decision = opened + 4 * STEP
    strategy.bot_loop_start(decision)
    assert strategy.confirm_position_increase(trade, 2, decision) is False
    position = LiveCampaign(1, trade.pair, opened, Decimal(8), Decimal(5), Decimal(0), Decimal(0))
    journal.publish(LiveWalletBasis(decision - STEP, Decimal(1011), (position,)))
    strategy.bot_loop_start(decision)
    assert strategy.confirm_position_increase(trade, 2, decision) is False
    marks[decision - STEP] = 3.625
    strategy.bot_loop_start(decision)
    assert strategy.confirm_position_increase(trade, 2, decision) is False

    journal.publish(LiveWalletBasis(decision, Decimal(1009), (position,)))
    marks[decision] = 3.875
    decision += STEP
    strategy.bot_loop_start(decision)
    assert strategy.confirm_position_increase(trade, 2, decision) is True
    exits.append(SimpleNamespace(ft_order_tag="derisk_level_3", order_filled_utc=decision - STEP))
    assert strategy.confirm_position_increase(trade, 3, decision) is False
    assert strategy.confirm_position_increase(trade, 2, decision) is True

    monkeypatch.setattr(
        NFIManualFlatBoostRebuyCap, "adjust_trade_position", lambda *args: (-1, "exit")
    )
    strategy.bot_loop_start(decision + STEP)
    assert strategy.confirm_position_increase(trade, 2, decision + STEP) is False
    assert strategy.adjust_trade_position(trade, decision + STEP) == (-1, "exit")

"""Bind the qualified V4 risk rules to the existing 14-slot live strategy."""

import logging
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path

from deploy.nfi80_rebuy_cap_paper.strategy.NFIManualFlatBoostRebuyCap import (
    NFIManualFlatBoostRebuyCap,
)
from freqtrade.persistence import Trade
from research.crypto.nfi_execution_parity_20261130.replay import read as read_verified
from research.crypto.nfi_tail_risk_20261201.first_rebuy_forward_marks import (
    STEP,
    WalletMark,
    assess_repeated_add,
    utc_clock,
)
from research.crypto.nfi_tail_risk_20261201.first_rebuy_live_binding import LiveFirstRebuyPartial
from research.crypto.nfi_tail_risk_20261201.first_rebuy_live_feed import (
    LiveWalletJournal,
    LiveWalletMarkReader,
)
from research.crypto.nfi_tail_risk_20261201.first_rebuy_live_marks import LiveWalletMark
from research.crypto.nfi_tail_risk_20261201.post_derisk_entry_limit import PostDeriskEntryLimit


logger = logging.getLogger(__name__)
ENTRY_NAV = "nfi_v4_first_rebuy_entry_nav"
VARIANT = "native_v4_first_rebuy_partial"


def read_opening_reconstruction(reference, account):
    if reference is None:
        return {}
    evidence = read_verified(reference)
    if evidence["account_scope"] != account:
        raise ValueError("Reconstructed openings belong to another account")
    return evidence["anchors"]


def validated_opening_nav(trade, row):
    entries = trade.select_filled_orders(trade.entry_side)
    opened = utc_clock(row["opened"])
    clock = utc_clock(row["clock"])
    nav = float(row["nav_usdt"])
    if (
        not entries
        or opened != utc_clock(entries[0].order_filled_utc)
        or clock != opened.floor(STEP) - STEP
        or not isfinite(nav)
        or nav <= 0
    ):
        raise ValueError("Live trade contains an invalid opening NAV")
    return WalletMark(clock, nav, ())


class NFIManualFlatBoostTailRisk(PostDeriskEntryLimit, NFIManualFlatBoostRebuyCap):
    def version(self):
        return f"{super().version()}-{VARIANT}"

    def attach_verified_risk_inputs(self, qualification, read_mark):
        """Attach the native-history qualification and the account's verified mark reader."""
        cases = {f"{phase}/{fee}bp" for phase in ("primary", "stress") for fee in (8, 15)}
        fraction = qualification["loss_budget_fraction"]
        if (
            qualification["variant"] != VARIANT
            or not qualification["primary_passed"]
            or not qualification["stress_passed"]
            or qualification["orders_enabled"] is not False
            or set(qualification["verified_historical_cases"]) != cases
            or qualification["use_after_derisk_guard"] is not False
            or not isfinite(fraction)
            or not 0 < fraction < 1
            or not (callable(read_mark) or isinstance(read_mark, LiveWalletJournal))
        ):
            raise ValueError(
                "The live candidate requires qualified history and verified wallet marks"
            )
        self._risk_inputs = qualification, read_mark

    def bot_start(self, **kwargs):
        if not hasattr(self, "_risk_inputs"):
            self._attach_configured_journal()
        super().bot_start(**kwargs)
        qualification, wallet_marks = self._risk_inputs
        self._read_mark = (
            LiveWalletMarkReader(wallet_marks, self.dp)
            if isinstance(wallet_marks, LiveWalletJournal)
            else wallet_marks
        )
        thresholds = qualification["native_v4_thresholds"]
        current_thresholds = {
            name: getattr(self, name)
            for name in dir(self)
            if name.startswith("system_v4_stop_threshold_")
        }
        if (
            not thresholds
            or current_thresholds != thresholds
            or self.system_v4_stops_enable is not False
        ):
            raise ValueError("Live V4 stop thresholds differ from the qualified native history")
        self._loss_budget = qualification["loss_budget_fraction"]
        self._mark_clock = None
        self._current_mark = None
        self._recent_marks = {}
        self._live_rebuy = LiveFirstRebuyPartial(self)
        self.system_v4_stops_enable = True

    def _attach_configured_journal(self):
        setup = self.config.get("nfi_live_risk")
        if setup is None:
            raise ValueError("No verified risk inputs were attached before startup")
        qualification = read_verified(setup["historical_qualification"])
        directory = Path(setup["journal_dir"]).resolve(strict=True)
        if not directory.is_dir() or directory.stat().st_mode & 0o077:
            raise ValueError("Wallet journal directory must be private")
        scope = setup.get("account_scope")
        if (
            not isinstance(scope, str)
            or len(scope) != 64
            or any(c not in "0123456789abcdef" for c in scope)
        ):
            raise ValueError("The release lacks a verified journal account scope")
        journal = LiveWalletJournal(directory, scope)
        bucket = utc_clock(datetime.now(UTC)).floor(STEP) - STEP
        if journal.read(bucket) is None:
            logger.warning("No verified wallet basis for %s; NFI entries and increases are deferred", bucket)
        self._legacy_openings = read_opening_reconstruction(
            setup.get("opening_reconstruction"), scope
        )
        self.attach_verified_risk_inputs(qualification, journal)

    def informative_pairs(self):
        pairs = super().informative_pairs()
        if isinstance(getattr(self, "_read_mark", None), LiveWalletMarkReader):
            bucket = utc_clock(datetime.now(UTC)).floor(STEP) - STEP
            pairs = [*pairs, *self._read_mark.informative_pairs(bucket)]
        return pairs

    def bot_loop_start(self, current_time, **kwargs):
        super().bot_loop_start(current_time, **kwargs)
        clock = utc_clock(current_time).floor(STEP) - STEP
        if self._mark_clock != clock:
            self._mark_clock = clock
            self._current_mark = None
            self._recent_marks = {k: v for k, v in self._recent_marks.items() if k >= clock - STEP}
        if self._current_mark is not None:
            return
        mark = self._read_mark(clock)
        if mark is None:
            return
        if (
            not isinstance(mark, LiveWalletMark)
            or mark.clock != clock
            or not isfinite(mark.marked_equity_usdt)
            or mark.marked_equity_usdt <= 0
        ):
            raise ValueError("Invalid live wallet mark at the previous five-minute boundary")
        self._current_mark = mark
        self._recent_marks[clock] = mark
        for trade in Trade.get_trades_proxy(is_open=True):
            self._record_entry_nav(trade)

    def _record_entry_nav(self, trade):
        if trade.is_short or trade.get_custom_data(ENTRY_NAV) is not None:
            return
        entries = trade.select_filled_orders(trade.entry_side)
        if not entries or entries[0].order_filled_utc is None:
            return
        opened = utc_clock(entries[0].order_filled_utc)
        anchor = self._recent_marks.get(opened.floor(STEP) - STEP)
        if anchor is None:
            anchor = self._entry_nav(trade)
        if anchor is not None:
            trade.set_custom_data(
                ENTRY_NAV,
                {
                    "opened": opened.isoformat(),
                    "clock": anchor.clock.isoformat(),
                    "nav_usdt": anchor.marked_equity_usdt,
                },
            )

    def order_filled(self, pair, trade, order, current_time, **kwargs):
        super().order_filled(pair, trade, order, current_time, **kwargs)
        if order.ft_order_side == trade.entry_side:
            self._record_entry_nav(trade)

    def _has_current_wallet_mark(self, current_time):
        mark = self._current_mark
        return mark is not None and mark.clock == utc_clock(current_time).floor(STEP) - STEP

    def confirm_trade_entry(
        self, pair, order_type, amount, rate, time_in_force, current_time, entry_tag, side, **kwargs
    ):
        if not self._has_current_wallet_mark(current_time):
            return False
        return super().confirm_trade_entry(
            pair, order_type, amount, rate, time_in_force, current_time, entry_tag, side, **kwargs
        )

    def confirm_position_increase(self, trade, amount, current_time, **kwargs):
        if not self._has_current_wallet_mark(current_time):
            return False
        if not super().confirm_position_increase(trade, amount, current_time, **kwargs):
            return False
        if trade.is_short:
            return True
        anchor = self._entry_nav(trade)
        approved, reason = assess_repeated_add(
            trade, current_time, self._current_mark, anchor, self._loss_budget
        )
        if not approved:
            logger.info("NFI position increase deferred for %s, %s", trade.pair, reason)
        return approved

    def _entry_nav(self, trade):
        row = trade.get_custom_data(ENTRY_NAV)
        if row is None:
            row = getattr(self, "_legacy_openings", {}).get(str(trade.id))
        return validated_opening_nav(trade, row) if row is not None else None

    def adjust_trade_position(self, trade, current_time, *args, **kwargs):
        try:
            return super().adjust_trade_position(trade, current_time, *args, **kwargs)
        finally:
            for clip in self._live_rebuy.requests:
                logger.info("NFI first-rebuy clip proposed for %s, %s", trade.id, clip)
            self._live_rebuy.requests.clear()

"""Collect verified Binance wallet bases and make them available without order-path I/O."""

import json
import logging
import os
import stat
from dataclasses import asdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import NamedTemporaryFile

from freqtrade.enums import CandleType
from freqtrade.util.datetime_helpers import dt_ts

from .first_rebuy_forward_marks import STEP, price_at_completed_open, utc_clock
from .first_rebuy_live_marks import (
    LiveCampaign,
    LiveWalletBasis,
    capture_live_wallet,
    mark_live_wallet,
)


logger = logging.getLogger(__name__)


class LiveWalletCollector:
    """Capture a boundary through the native Binance adapter. Run outside the bot loop."""

    def __init__(self, exchange, *, read_leo_inventory=None):
        self.exchange = exchange
        self.read_leo_inventory = read_leo_inventory
        self._executions = {}

    def capture(self, bucket, trades):
        clock = utc_clock(bucket)
        cutoff = clock.value // 1_000_000
        trades = tuple(trades)
        leo = self.read_leo_inventory(clock) if self.read_leo_inventory is not None else None
        snapshot = self.exchange.observe_margin_account()
        executions = {}
        funding = {}
        active_cache = {}
        for trade in trades:
            fills = trade.select_filled_orders()
            if not fills:
                raise ValueError("The wallet basis has a native trade without settled fills")
            rows = []
            for order in fills:
                key = trade.pair, order.order_id, order.safe_filled, order.order_filled_utc
                cached = self._executions.get(key)
                active_cache[key] = (
                    cached if cached is not None else self._fetch_fills(trade.pair, order, cutoff)
                )
                rows.extend(active_cache[key])
            first_ms = min(int(row["time"]) for row in rows)
            executions[trade.id] = rows
            funding[trade.id] = self.exchange.get_settled_funding(trade.pair, first_ms, cutoff)
        basis = capture_live_wallet(clock, snapshot, trades, executions, funding, leo_inventory=leo)
        self._executions = active_cache
        return basis

    def _fetch_fills(self, pair, order, cutoff):
        earliest = order.order_date_utc
        settled = order.order_filled_utc
        if settled is None or dt_ts(settled) >= cutoff:
            raise ValueError("A settled execution lacks proof it preceded the mark")
        end = min(dt_ts(settled) + 5000, cutoff - 1)
        if (end - dt_ts(earliest - timedelta(seconds=5))) >= 7 * 86400 * 1000:
            raise ValueError("The order execution interval exceeds the native query window")
        fills = self.exchange.get_trades_for_order(
            order.order_id,
            pair,
            earliest,
            params={"orderId": order.order_id, "endTime": end, "limit": 1000},
        )
        rows = tuple(item["info"] for item in fills)
        if not rows or len(rows) >= 1000:
            raise ValueError("Native exchange did not return a complete order execution receipt")
        return rows


class LiveWalletJournal:
    """Share immutable, account-scoped wallet bases between the collector and strategy."""

    def __init__(self, directory: Path, account_scope: str):
        self.directory = directory
        self.account_scope = account_scope

    def _path(self, bucket):
        clock = utc_clock(bucket)
        if clock != clock.floor(STEP):
            raise ValueError("Wallet journal requires an aligned five-minute bucket")
        return self.directory / (clock.strftime("%Y%m%dT%H%MZ") + ".json")

    def publish(self, basis: LiveWalletBasis):
        target = self._path(basis.clock)
        payload = {"scope": self.account_scope, "basis": asdict(basis)}
        with NamedTemporaryFile(mode="w", dir=self.directory, encoding="utf-8") as staging:
            json.dump(payload, staging, default=str, allow_nan=False)
            staging.write("\n")
            staging.flush()
            os.fsync(staging.fileno())
            os.link(staging.name, target)
        return target

    def read(self, bucket) -> LiveWalletBasis | None:
        path = self._path(bucket)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, encoding="utf-8") as source:
            info = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
                or info.st_size > 256 * 1024
            ):
                raise ValueError("Wallet basis is not a private bounded account snapshot")
            payload = json.load(source)
        row = payload["basis"]
        clock = utc_clock(row["clock"])
        if payload["scope"] != self.account_scope or clock != utc_clock(bucket):
            raise ValueError("Wallet basis belongs to a different account or clock")
        campaigns = tuple(
            LiveCampaign(
                row["trade_id"],
                row["pair"],
                utc_clock(row["opened"]),
                Decimal(row["signed_quantity"]),
                Decimal(row["entry_price"]),
                Decimal(row["exit_fee"]),
                Decimal(row["booked_usdt"]),
            )
            for row in row["campaigns"]
        )
        balance = Decimal(row["wallet_balance"])
        if not balance.is_finite() or any(not _valid_campaign(position) for position in campaigns):
            raise ValueError("Wallet basis contains invalid campaign values")
        return LiveWalletBasis(clock, balance, campaigns)


def _valid_campaign(position):
    values = (
        position.signed_quantity,
        position.entry_price,
        position.exit_fee,
        position.booked_usdt,
    )
    return (
        type(position.trade_id) is int
        and position.trade_id > 0
        and position.pair.endswith("/USDT:USDT")
        and all(value.is_finite() for value in values)
        and position.signed_quantity != 0
        and position.entry_price > 0
        and position.exit_fee >= 0
    )


class LiveWalletMarkReader:
    def __init__(self, journal: LiveWalletJournal, data_provider):
        self.journal = journal
        self.dp = data_provider
        self._clock = None
        self._basis = None
        self._reported_rejection = None

    def _read_basis(self, bucket):
        if self._clock != bucket or self._basis is None:
            self._clock = bucket
            try:
                self._basis = self.journal.read(bucket)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, InvalidOperation):
                self._basis = None
                if self._reported_rejection != bucket:
                    logger.warning("NFI verified wallet basis was unreadable at %s", bucket)
                    self._reported_rejection = bucket
        return self._basis

    def informative_pairs(self, bucket):
        basis = self._read_basis(bucket)
        if basis is None:
            return []
        return [(position.pair, "5m", CandleType.MARK) for position in basis.campaigns]

    def __call__(self, bucket):
        basis = self._read_basis(bucket)
        if basis is None:
            return None

        def mark(pair, clock):
            frame = self.dp.ohlcv(pair, timeframe="5m", copy=False, candle_type=CandleType.MARK)
            return price_at_completed_open(frame, clock)

        return mark_live_wallet(bucket, bucket + STEP, basis.wallet_balance, basis.campaigns, mark)

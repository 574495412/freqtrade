"""Collect a wallet basis from the production Binance worker's native ledger and profile."""

import argparse
import json
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from hashlib import sha256
from pathlib import Path
from traceback import extract_tb

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, joinedload

from deploy.nfi80_rebuy_cap_paper.cutover import ACCOUNT
from freqtrade.configuration.load_config import load_from_files
from freqtrade.enums import MarginMode, RunMode, TradingMode
from freqtrade.exchange.binance import Binance
from freqtrade.persistence import Trade
from freqtrade.resolvers import ExchangeResolver
from research.crypto.nfi_tail_risk_20261201.first_rebuy_forward_marks import STEP, utc_clock
from research.crypto.nfi_tail_risk_20261201.first_rebuy_live_feed import (
    LiveWalletCollector,
    LiveWalletJournal,
)
from research.crypto.nfi_tail_risk_20261201.first_rebuy_live_marks import (
    LEO_PAIR,
    LEO_SYMBOL,
    LeoWalletInventory,
    _booked_funding,
    amount,
)


def account_scope(config):
    key = config["exchange"]["key"]
    if not key:
        raise ValueError("The native Binance profile lacks a credential identity")
    return sha256(f"binance:isolated:USDT:{key}".encode()).hexdigest()


def read_native_positions(ledger: Path):
    path = ledger.resolve(strict=True)
    engine = create_engine(f"sqlite:///{path.as_uri()}?mode=ro&uri=true")
    try:
        with Session(engine, autoflush=False) as session:
            query = select(Trade).where(Trade.is_open.is_(True)).options(joinedload(Trade.orders))
            trades = tuple(session.scalars(query).unique())
            session.expunge_all()
            return trades
    finally:
        engine.dispose()


def read_leo_inventory(exchange: Binance, path: Path, clock) -> LeoWalletInventory | None:
    """Verify the Leo ledger and carry its open campaign into the same USDT NAV."""
    info = path.lstat()
    if path.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("The Leo wallet journal must be a private file owned by the observer")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        symbol, saved = db.execute(
            "SELECT symbol,quantity FROM grid_state WHERE singleton=1"
        ).fetchone()
        stored_scope, environment = db.execute(
            "SELECT account_scope,environment FROM shared_margin_binding WHERE singleton=1"
        ).fetchone()
        quantity = Decimal(saved)
        if (symbol != LEO_SYMBOL or environment != "mainnet"
                or not quantity.is_finite() or quantity < 0):
            raise ValueError("Expected the enrolled mainnet HYPE long journal")
        if not quantity:
            return None
        rows = db.execute(
            """SELECT orders.rowid,orders.side,orders.broker_order_id,fills.trade_id,fills.receipt
               FROM fills JOIN orders USING (client_id)
               ORDER BY json_extract(fills.receipt,'$.timestamp_ms'),fills.trade_id"""
        ).fetchall()

    cutoff = clock.value // 1_000_000
    inventory = booked = Decimal(0)
    opening_order = opened_ms = 0
    for order_id, side, broker_id, trade_id, payload in rows:
        fill = json.loads(payload)
        filled = amount(fill, "quantity")
        stamp = fill["timestamp_ms"]
        if (fill["symbol"] != LEO_SYMBOL or fill["broker_order_id"] != broker_id
                or fill["trade_id"] != trade_id or fill["commission_asset"] != "USDT"
                or side not in {"BUY", "SELL"} or not 0 < stamp < cutoff or filled <= 0):
            raise ValueError("Leo wallet basis has unverified execution evidence")
        if not inventory:
            opening_order, opened_ms, booked = order_id, stamp, Decimal(0)
        inventory += filled if side == "BUY" else -filled
        if inventory < 0:
            raise ValueError("Leo fills over-reduce the durable long position")
        booked += amount(fill, "realized_pnl") - amount(fill, "commission")
    if inventory != quantity:
        raise ValueError("Leo fills do not cover its recorded position")

    wallet, = [row for row in exchange._api.fapiPrivateV3GetBalance() if row["asset"] == "USDT"]
    alias = wallet.get("accountAlias")
    if not isinstance(alias, str) or not alias:
        raise ValueError("The signed Binance response has no wallet identity")
    scope = sha256(f"binance:usdm:USDT:mainnet:{alias}".encode()).hexdigest()
    if scope != stored_scope:
        raise ValueError("Leo journal does not belong to the NFI account")
    commission = exchange._api.fapiPrivateGetCommissionRate({"symbol": LEO_SYMBOL})
    fee = amount(commission, "takerCommissionRate")
    if commission.get("symbol") != LEO_SYMBOL or fee < 0:
        raise ValueError("Leo exit fee was not confirmed for HYPEUSDT")
    funding = exchange.get_settled_funding(LEO_PAIR, opened_ms, cutoff)
    booked += _booked_funding(funding, LEO_PAIR, opened_ms, cutoff)
    opened = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=opened_ms)
    return LeoWalletInventory(opening_order, utc_clock(opened), quantity, fee, booked)


def capture_once(collector, ledger: Path, journal: LiveWalletJournal, now):
    clock = utc_clock(now).floor(STEP)
    basis = journal.read(clock)
    if basis is None:
        basis = collector.capture(clock, read_native_positions(ledger))
        journal.publish(basis)
    return {"bucket": clock.isoformat(), "open_campaigns": len(basis.campaigns)}


def config_for_observer(account):
    config = load_from_files([str(account / name) for name in ("config.json", "credentials.json")])
    if (
        config["dry_run"] is not False
        or config["exchange"]["name"] != "binance"
        or config["trading_mode"] != TradingMode.FUTURES
        or config["margin_mode"] != MarginMode.ISOLATED
        or config["stake_currency"] != "USDT"
    ):
        raise ValueError("Wallet observer requires the existing Binance USDT isolated profile")
    config["runmode"] = RunMode.LIVE
    config["trading_mode"] = TradingMode.FUTURES
    config["margin_mode"] = MarginMode.ISOLATED
    config["exchange"].update(enable_ws=False, log_responses=False)
    return config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal_dir", type=Path)
    parser.add_argument("--leo-journal", type=Path)
    args = parser.parse_args()
    try:
        config = config_for_observer(ACCOUNT)
        directory = args.journal_dir.resolve(strict=True)
        if not directory.is_dir() or directory.stat().st_mode & 0o077:
            raise ValueError("Wallet journal directory must be private")
        journal = LiveWalletJournal(directory, account_scope(config))
        exchange = ExchangeResolver.load_exchange(config, validate=False)
        try:
            if not isinstance(exchange, Binance):
                raise ValueError("Native wallet observation requires the Binance adapter")
            read_leo = None
            if args.leo_journal is not None:
                read_leo = partial(read_leo_inventory, exchange, args.leo_journal)
            collector = LiveWalletCollector(exchange, read_leo_inventory=read_leo)
            result = capture_once(collector, ACCOUNT / "trades.sqlite", journal, datetime.now(UTC))
        finally:
            exchange.close()
        print(json.dumps(result))
    except Exception as error:
        # Request errors can contain the signed exchange URL.
        source = extract_tb(error.__traceback__)[-1]
        location = f"{Path(source.filename).name}:{source.lineno}"
        raise SystemExit(
            f"No wallet basis published: {type(error).__name__} at {location}"
        ) from None


if __name__ == "__main__":
    main()

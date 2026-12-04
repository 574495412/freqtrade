"""Collect a wallet basis from the production Binance worker's native ledger and profile."""

import argparse
import json
from datetime import UTC, datetime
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
            result = capture_once(
                LiveWalletCollector(exchange), ACCOUNT / "trades.sqlite", journal, datetime.now(UTC)
            )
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

"""Audit a saved Binance USD-M wallet and native ledger without contacting the venue."""

import argparse
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from deploy.runtime_recovery_20261111.preflight import compare_positions
from research.crypto.nfi_execution_parity_20261130.replay import read, receipt, save


USDT_QUANTUM = Decimal("0.00000001")


def amount(row, field):
    number = Decimal(str(row[field]))
    if not number.is_finite():
        raise ValueError(f"Non-finite value in {field}")
    return number


def displayed_unit(number):
    return Decimal(1).scaleb(number.as_tuple().exponent)


def one_way_positions(rows):
    positions = {}
    for row in rows:
        if not amount(row, "positionAmt"):
            continue
        symbol = row["symbol"]
        if symbol in positions or row["positionSide"] != "BOTH" or not symbol.endswith("USDT"):
            raise ValueError("Snapshot must contain one-way USDT positions")
        positions[symbol] = row
    return positions


def reconcile_wallet_inventory(account, position_risk, ledger_trades):
    """Reconcile the booked balance and inventory shared by the two venue responses."""
    account_positions = one_way_positions(account["positions"])
    risk_positions = one_way_positions(position_risk)
    if account_positions.keys() != risk_positions.keys():
        raise ValueError("Account and position-risk snapshots cover different positions")
    compare_positions("futures", ledger_trades, account)

    assets = [row for row in account["assets"] if row["asset"] == "USDT"]
    if len(assets) != 1:
        raise ValueError("Expected one USDT wallet in the account snapshot")
    asset = assets[0]
    wallet = amount(asset, "walletBalance")
    gross_equity = amount(asset, "marginBalance")
    unrealized = amount(asset, "unrealizedProfit")
    checks = (
        gross_equity - wallet - unrealized,
        wallet - amount(account, "totalWalletBalance"),
        gross_equity - amount(account, "totalMarginBalance"),
        unrealized - amount(account, "totalUnrealizedProfit"),
        unrealized - sum(amount(row, "unrealizedProfit") for row in account_positions.values()),
    )
    maximum_wallet_error = max(abs(error) for error in checks)
    if maximum_wallet_error > USDT_QUANTUM * max(1, len(account_positions)):
        raise ValueError("USDT cash, marked equity and position PnL disagree")

    for symbol, row in account_positions.items():
        risk = risk_positions[symbol]
        if (
            amount(risk, "positionAmt") != amount(row, "positionAmt")
            or int(row["updateTime"]) != int(risk["updateTime"])
            or risk["marginAsset"] != "USDT"
            or min(amount(risk, "entryPrice"), amount(risk, "markPrice")) <= 0
        ):
            raise ValueError("Position changed between the account and risk snapshots")
    return wallet, account_positions, risk_positions, maximum_wallet_error


def audit_wallet(account, position_risk, ledger_trades):
    """Reconcile saved positions and prove how gross USDT equity is decomposed."""
    _, account_positions, risk_positions, maximum_wallet_error = reconcile_wallet_inventory(
        account, position_risk, ledger_trades
    )
    maximum_mark_move_bps = Decimal(0)
    maximum_mark_error_usdt = Decimal(0)
    for symbol, row in account_positions.items():
        risk = risk_positions[symbol]
        quantity = amount(row, "positionAmt")
        entry = amount(risk, "entryPrice")
        risk_mark = amount(risk, "markPrice")

        # Use the mark embedded in each response. The two requests need not share a mark.
        account_notional = amount(row, "notional")
        account_mark = account_notional / quantity
        if account_mark <= 0:
            raise ValueError("The account notional and signed quantity disagree")
        account_error = abs(account_notional - quantity * entry - amount(row, "unrealizedProfit"))
        risk_error = abs(quantity * (risk_mark - entry) - amount(risk, "unRealizedProfit"))
        # Binance may round each reported price, notional or PnL to its displayed precision.
        entry_tolerance = USDT_QUANTUM + abs(quantity) * displayed_unit(entry)
        account_tolerance = entry_tolerance + displayed_unit(account_notional)
        risk_tolerance = entry_tolerance + abs(quantity) * displayed_unit(risk_mark)
        if account_error > account_tolerance or risk_error > risk_tolerance:
            raise ValueError("Reported unrealized PnL differs from the position and mark")
        maximum_mark_error_usdt = max(maximum_mark_error_usdt, account_error, risk_error)
        maximum_mark_move_bps = max(
            maximum_mark_move_bps, abs(account_mark / risk_mark - 1) * 10_000
        )

    return {
        "ledger_open_trade_count": len(ledger_trades),
        "venue_open_position_count": len(account_positions),
        "maximum_wallet_identity_error_usdt": str(maximum_wallet_error),
        "maximum_position_pnl_identity_error_usdt": str(maximum_mark_error_usdt),
        "maximum_between_snapshot_mark_difference_bps": str(maximum_mark_move_bps),
    }


def audit_files(account_path, risk_path, ledger_path):
    account, risk, ledger = (receipt(p) for p in (account_path, risk_path, ledger_path))
    with closing(sqlite3.connect(f"{ledger_path.as_uri()}?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute("SELECT pair, amount, is_short FROM trades WHERE is_open = 1")
        trades = [dict(row) for row in rows]
    metrics = audit_wallet(read(account), read(risk), trades)
    if receipt(ledger_path) != ledger:
        raise ValueError("The archived ledger changed during the audit")
    return {
        "passed": True,
        "scope": "archived_existing_account_gross_equity_identity",
        "verifier": receipt(Path(__file__).resolve()),
        "sources": {"account": account, "position_risk": risk, "native_ledger": ledger},
        "metrics": metrics,
        "previous_five_minute_anchor_verified": False,
        "campaign_fee_funding_ledger_verified": False,
        "current_runtime_verified": False,
        "orders_submitted": 0,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("account", "position_risk", "ledger", "output"):
        parser.add_argument(argument, type=Path)
    args = parser.parse_args()
    inputs = tuple(p.resolve(strict=True) for p in (args.account, args.position_risk, args.ledger))
    output = args.output.resolve()
    if output in inputs:
        parser.error("output must differ from the archived inputs")
    save(output, audit_files(*inputs))


if __name__ == "__main__":
    main()

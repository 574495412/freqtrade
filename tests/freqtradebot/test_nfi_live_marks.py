import json
import sqlite3
from decimal import Decimal
from hashlib import sha256
from unittest.mock import Mock

import pandas as pd
import pytest

from deploy.nfi80_rebuy_cap_paper.live_wallet_observer import read_leo_inventory
from freqtrade.exchange.binance import (
    BinanceFundingHistory,
    BinanceFundingPayment,
    BinanceMarginObservation,
)
from freqtrade.persistence import LocalTrade, Order
from research.crypto.nfi_tail_risk_20261201.first_rebuy_forward_marks import (
    STEP,
    WalletMark,
    assess_repeated_add,
)
from research.crypto.nfi_tail_risk_20261201.first_rebuy_live_account_audit import audit_wallet
from research.crypto.nfi_tail_risk_20261201.first_rebuy_live_feed import (
    LiveWalletCollector,
    LiveWalletJournal,
    LiveWalletMarkReader,
)
from research.crypto.nfi_tail_risk_20261201.first_rebuy_live_marks import (
    capture_live_wallet,
    mark_live_wallet,
    reconcile_live_campaign,
)


@pytest.fixture
def partially_reduced_campaign():
    pair = "ADA/USDT:USDT"
    opened = pd.Timestamp("2026-11-12T00:00:00Z")
    basis = opened + 3 * STEP
    order_fills = [
        ("buy", 5, 100, "0.2", "0"),
        ("buy", 5, 100, "0.2", "0"),
        ("sell", 4, 120, "0.192", "80"),
    ]
    trade = LocalTrade(id=1, pair=pair, amount=6, fee_open=0.0004, fee_close=0.0004)
    trade.orders = []
    executions = []
    for index, (side, quantity, price, fee, pnl) in enumerate(order_fills):
        filled = opened + index * STEP
        trade.orders.append(
            Order(
                order_id=str(index + 10),
                ft_order_side=side,
                status="closed",
                ft_is_open=False,
                filled=quantity,
                average=price,
                order_date=filled.to_pydatetime(),
                order_filled_date=filled.to_pydatetime(),
            )
        )
        executions.append(
            {
                "orderId": index + 10,
                "symbol": "ADAUSDT",
                "positionSide": "BOTH",
                "id": index + 1,
                "time": filled.value // 1_000_000,
                "side": side.upper(),
                "qty": str(quantity),
                "commissionAsset": "USDT",
                "commission": fee,
                "realizedPnl": pnl,
            }
        )
    risk = {
        "symbol": "ADAUSDT",
        "positionSide": "BOTH",
        "marginAsset": "USDT",
        "positionAmt": "6",
        "entryPrice": "100",
        "updateTime": executions[-1]["time"],
    }
    funding = BinanceFundingHistory(
        pair,
        opened.value // 1_000_000,
        basis.value // 1_000_000,
        (BinanceFundingPayment(10, basis.value // 1_000_000 - 15_000, Decimal("-3.25")),),
    )
    return trade, basis, risk, executions, funding


def test_live_mark_keeps_booked_cash_out_of_open_account_pnl(partially_reduced_campaign):
    trade, basis, risk, executions, funding = partially_reduced_campaign
    position = reconcile_live_campaign(trade, basis, risk, executions, funding)
    assert position.booked_usdt == Decimal("76.158")
    decision = basis + STEP
    # Exchange cash includes booked PnL, commissions and funding from this still-open trade.
    wallet = Decimal("1076.158")
    mark = mark_live_wallet(basis, decision, wallet, [position], lambda *_: 110.0)
    assert mark.marked_equity_usdt == pytest.approx(1135.894)
    assert mark.positions[0][1] == pytest.approx(135.894)

    entry_nav = WalletMark(position.opened.floor(STEP) - STEP, 1000.0, ())
    assert assess_repeated_add(trade, decision, mark, entry_nav, 0.02) == (True, None)
    loss = mark_live_wallet(basis, decision, wallet, [position], lambda *_: 50.0)
    assert assess_repeated_add(trade, decision, loss, entry_nav, 0.02) == (
        False,
        "repeated_add_loss_budget",
    )
    assert mark_live_wallet(basis, decision, wallet, [position], lambda *_: None) is None
    with pytest.raises(ValueError, match="immediately preceding"):
        mark_live_wallet(basis, decision + STEP, wallet, [position], lambda *_: 100.0)


@pytest.mark.parametrize("invalid", ["duplicate", "missing_fill", "no_funding", "future_funding"])
def test_live_mark_refuses_unreconciled_receipts(partially_reduced_campaign, invalid):
    trade, basis, risk, executions, funding = partially_reduced_campaign
    if invalid == "duplicate":
        executions.append(executions[-1].copy())
    elif invalid == "missing_fill":
        executions.pop()
    elif invalid == "no_funding":
        funding = None
    else:
        funding = funding._replace(
            payments=(BinanceFundingPayment(1, funding.end_ms, Decimal("-3.25")),)
        )
    with pytest.raises(ValueError):
        reconcile_live_campaign(trade, basis, risk, executions, funding)


def test_wallet_capture_rejects_same_bucket_cash_updates(partially_reduced_campaign, tmp_path):
    trade, clock, risk, executions, funding = partially_reduced_campaign
    start = clock.value // 1_000_000
    asset = {
        "asset": "USDT",
        "walletBalance": "1076.158",
        "unrealizedProfit": "60",
        "marginBalance": "1136.158",
        "updateTime": start - 15000,
    }
    account = {
        "assets": [asset],
        "totalWalletBalance": "1076.158",
        "totalMarginBalance": "1136.158",
        "totalUnrealizedProfit": "60",
        "positions": [{**risk, "unrealizedProfit": "60", "notional": "660"}],
    }
    observation = BinanceMarginObservation(
        start + 2,
        start + 30,
        account,
        [{**risk, "markPrice": "110", "unRealizedProfit": "60"}],
    )
    basis = capture_live_wallet(
        clock, observation, [trade], {trade.id: executions}, {trade.id: funding}
    )
    assert basis.wallet_balance == Decimal("1076.158")
    assert basis.campaigns[0].booked_usdt == Decimal("76.158")
    rows = {str(row["orderId"]): [{"info": row}] for row in executions}
    exchange = Mock()
    exchange.observe_margin_account.return_value = observation
    exchange.get_trades_for_order.side_effect = lambda order_id, *_, **__: rows[order_id]
    exchange.get_settled_funding.return_value = funding
    collector = LiveWalletCollector(exchange)
    assert collector.capture(clock, [trade]) == basis
    assert collector.capture(clock, [trade]) == basis
    assert exchange.get_trades_for_order.call_count == len(executions)
    journal = LiveWalletJournal(tmp_path, "test-wallet")
    p = journal.publish(basis)
    assert not p.stat().st_mode & 0o077
    assert journal.read(clock) == basis
    with pytest.raises(FileExistsError):
        journal.publish(basis)
    with pytest.raises(ValueError, match="different account"):
        LiveWalletJournal(tmp_path, "different-wallet").read(clock)

    # Binance can return a current mark and PnL rounded at different precisions.
    # The independently priced historical basis depends on the settled data.
    quote = observation.position_risk[0]
    quote.update(entryPrice="100.0000000000", markPrice="110.00000002")
    ledger = [{"pair": trade.pair, "amount": trade.amount, "is_short": trade.is_short}]
    with pytest.raises(ValueError, match="Reported unrealized PnL differs"):
        audit_wallet(account, observation.position_risk, ledger)
    assert capture_live_wallet(
        clock, observation, [trade], {trade.id: executions}, {trade.id: funding}
    ) == basis

    asset["updateTime"] = start
    with pytest.raises(ValueError, match="balance update before the mark boundary"):
        capture_live_wallet(
            clock, observation, [trade], {trade.id: executions}, {trade.id: funding}
        )


def test_shared_wallet_marks_verified_leo_without_assigning_its_trades_to_nfi(tmp_path):
    clock = pd.Timestamp("2026-11-12T01:00:00Z")
    cutoff = clock.value // 1_000_000
    opened = cutoff - 20_000
    path = tmp_path / "leo.sqlite"
    scope = sha256(b"binance:usdm:USDT:mainnet:same-account").hexdigest()
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE grid_state(singleton INTEGER PRIMARY KEY,symbol TEXT,quantity TEXT);
            INSERT INTO grid_state VALUES (1,'HYPEUSDT','2');
            CREATE TABLE shared_margin_binding(
                singleton INTEGER PRIMARY KEY,account_scope TEXT,environment TEXT
            );
            CREATE TABLE orders(client_id TEXT,side TEXT,broker_order_id INTEGER);
            INSERT INTO orders VALUES ('leo-first','BUY',123);
            CREATE TABLE fills(client_id TEXT,trade_id INTEGER,receipt TEXT);
        """)
        db.execute("INSERT INTO shared_margin_binding VALUES (1,?,'mainnet')", (scope,))
        db.execute("INSERT INTO fills VALUES ('leo-first',456,?)", (json.dumps({
            "symbol": "HYPEUSDT", "broker_order_id": 123, "trade_id": 456,
            "timestamp_ms": opened, "quantity": "2", "commission_asset": "USDT",
            "commission": "0.1", "realized_pnl": "0",
        }),))
    path.chmod(0o600)
    exchange = Mock()
    exchange._api.fapiPrivateV3GetBalance.return_value = [
        {"asset": "USDT", "accountAlias": "same-account"}
    ]
    exchange._api.fapiPrivateGetCommissionRate.return_value = {
        "symbol": "HYPEUSDT", "takerCommissionRate": "0.001"
    }
    exchange.get_settled_funding.return_value = BinanceFundingHistory(
        "HYPE/USDT:USDT", opened, cutoff, ()
    )
    leo = read_leo_inventory(exchange, path, clock)
    assert leo.quantity == 2 and leo.booked_usdt == Decimal("-0.1")
    risk = {"symbol": "HYPEUSDT", "positionSide": "BOTH", "marginAsset": "USDT",
            "positionAmt": "2", "entryPrice": "50", "markPrice": "55", "updateTime": opened}
    asset = {"asset": "USDT", "walletBalance": "1000", "marginBalance": "1010",
             "unrealizedProfit": "10", "updateTime": opened}
    account = {"assets": [asset], "totalWalletBalance": "1000", "totalMarginBalance": "1010",
               "totalUnrealizedProfit": "10", "positions": [{**risk, "unrealizedProfit": "10"}]}
    observation = BinanceMarginObservation(cutoff + 1, cutoff + 2, account, [risk])
    with pytest.raises(ValueError, match="Exchange position differs"):
        capture_live_wallet(clock, observation, [], {}, {})
    basis = capture_live_wallet(clock, observation, [], {}, {}, leo_inventory=leo)
    journal = LiveWalletJournal(tmp_path, "nfi-test-account")
    journal.publish(basis)
    provider = Mock()
    provider.ohlcv.return_value = pd.DataFrame({"date": [clock], "open": [55]})
    reader = LiveWalletMarkReader(journal, provider)
    assert reader.informative_pairs(clock)[0][0] == "HYPE/USDT:USDT"
    assert reader(clock).marked_equity_usdt == pytest.approx(1009.89)

    exchange._api.fapiPrivateV3GetBalance.return_value = [
        {"asset": "USDT", "accountAlias": "other"}
    ]
    with pytest.raises(ValueError, match="does not belong"):
        read_leo_inventory(exchange, path, clock)

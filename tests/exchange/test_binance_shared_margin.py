from decimal import Decimal
from threading import Event, RLock
from types import SimpleNamespace
from unittest.mock import Mock

import ccxt
import pytest

from freqtrade.enums import MarginMode, TradingMode
from freqtrade.exceptions import EntryOrderDeferred, OperationalException, TemporaryError
from freqtrade.exchange.binance import Binance
from freqtrade.freqtradebot import FreqtradeBot
from freqtrade.persistence import Order, Trade
from freqtrade.util.datetime_helpers import dt_now


shared = pytest.importorskip("src.trading.connectors.binance.usdm_margin_reservations")
bridge = pytest.importorskip("freqtrade.exchange.binance_shared_margin")


@pytest.fixture
def shared_wallet(tmp_path):
    incumbent_pair = "BTC/USDT:USDT"
    hype_pair = "HYPE/USDT:USDT"
    exchange = object.__new__(Binance)
    balance = Mock(
        return_value=[{"asset": "USDT", "accountAlias": "test-account", "availableBalance": "100"}]
    )
    setup = Mock(
        return_value={"dualSidePosition": False, "multiAssetsMargin": False, "canTrade": True}
    )
    premium = Mock(return_value={"symbol": "BTCUSDT", "markPrice": "90"})
    order_read = Mock()
    wire = Mock(
        side_effect=[
            ccxt.RequestTimeout("fixture accepted before response was lost"),
            {"id": "second", "status": "open", "type": "limit"},
            {"id": "exit", "status": "open", "type": "limit"},
        ]
    )
    exchange._config = {"dry_run": False, "stake_currency": "USDT"}
    exchange.trading_mode = TradingMode.FUTURES
    exchange.margin_mode = MarginMode.ISOLATED
    exchange._api = SimpleNamespace(
        urls={
            "api": {
                f"fapiPrivate{suffix}": f"https://fapi.binance.com/fapi/v{version}"
                for suffix, version in (("", 1), ("V2", 2), ("V3", 3))
            }
        },
        create_order=wire,
        fapiPrivateV3GetBalance=balance,
        fapiPrivateGetAccountConfig=setup,
        fapiPublicGetPremiumIndex=premium,
        fapiPrivateGetOrder=order_read,
        fapiPrivateGetUserTrades=Mock(),
        fapiPrivateV3GetAccount=Mock(),
    )
    exchange._markets = {
        incumbent_pair: {"id": "BTCUSDT", "settle": "USDT", "linear": True},
        hype_pair: {"id": "HYPEUSDT", "settle": "USDT", "linear": True},
    }
    exchange._cache_lock = RLock()
    exchange._entry_cooling_off = {}
    exchange.close = Mock()
    exchange._get_params = lambda *args: {}
    exchange._amount_to_contracts = lambda pair, value: value
    exchange._contracts_to_amount = lambda pair, value: value
    exchange.amount_to_precision = lambda pair, value: value
    exchange.price_to_precision = lambda pair, value: value
    exchange._order_needs_price = lambda side, ordertype: True
    exchange._check_entry_order_notional = Mock()
    exchange._lev_prep = Mock()
    exchange._log_exchange_response = Mock()
    exchange._order_contracts_to_amount = lambda order: order

    scope = shared.margin_account_scope("mainnet", "test-account")
    ledger = tmp_path / "shared.sqlite3"
    exchange._shared_usdm_entry = bridge.BinanceSharedMarginAdmission(
        exchange, {"ledger": str(ledger), "account_scope": scope, "fee_buffer_bps": "5"}
    )
    leo = shared.UsdMSharedMarginReservations(ledger, scope, "mainnet")
    entry = {
        "pair": incumbent_pair,
        "ordertype": "limit",
        "side": "buy",
        "amount": 1,
        "rate": 100,
        "leverage": 2,
    }
    return exchange, leo, entry


def test_leo_reserve_from_native_open_trades_excludes_already_posted_margin(
    shared_wallet, monkeypatch,
):
    exchange, _, _ = shared_wallet
    admission = exchange._shared_usdm_entry
    admission._publish_leo_reserve = True
    trade = SimpleNamespace(
        pair="BTC/USDT:USDT",
        amount=1,
        entry_side="buy",
        select_filled_orders=lambda side: [SimpleNamespace(stake_amount_filled=20)],
    )
    monkeypatch.setattr(bridge, "monotonic", lambda: 100)
    assert admission._read_nfi_reserve() is None
    admission.publish_nfi_reserve([trade], 100, 560, 14)
    assert admission._read_nfi_reserve() == Decimal("70")
    monkeypatch.setattr(bridge, "monotonic", lambda: 400)
    assert admission._read_nfi_reserve() is None
    trade.pair = "HYPE/USDT:USDT"
    admission.publish_nfi_reserve([trade], 100, 560, 14)
    assert admission._read_nfi_reserve() is None


def test_native_first_entry_and_addition_use_same_wallet_and_defer_unknown_retry(
    shared_wallet, tmp_path
):
    exchange, leo, entry = shared_wallet
    wire = exchange._api.create_order
    order_read = exchange._api.fapiPrivateGetOrder
    balance = exchange._api.fapiPrivateV3GetBalance
    premium = exchange._api.fapiPublicGetPremiumIndex
    with pytest.raises(TemporaryError):
        exchange.create_order(**entry)
    first_client_id = wire.call_args.args[-1]["newClientOrderId"]
    assert first_client_id.startswith("nf-")
    assert wire.call_count == 1
    order_read.side_effect = ccxt.OrderNotFound("fixture cannot yet locate the submitted order")
    with pytest.raises(EntryOrderDeferred, match="awaiting wallet reconciliation"):
        exchange.create_order(**entry, initial_order=False)
    leverage_changes = exchange._lev_prep.call_count
    with pytest.raises(EntryOrderDeferred, match="owned by Leo"):
        exchange.create_order(**{**entry, "pair": "HYPE/USDT:USDT"})
    assert wire.call_count == 1 and exchange._lev_prep.call_count == leverage_changes
    with pytest.raises(shared.UsdMObservationError, match="insufficient"):
        leo.reserve("leo-first", "leo", "HYPEUSDT", Decimal(40), lambda: Decimal(100))

    order_read.side_effect = None
    order_read.return_value = {
        "clientOrderId": first_client_id,
        "symbol": "BTCUSDT",
        "status": "CANCELED",
        "executedQty": "0.5",
    }
    with pytest.raises(EntryOrderDeferred, match="still has possible exposure"):
        exchange.create_order(**entry, initial_order=False)
    order_read.return_value["executedQty"] = "0"
    assert exchange.create_order(**entry, initial_order=False)["id"] == "second"
    order_read.assert_called_with({"symbol": "BTCUSDT", "origClientOrderId": first_client_id})
    assert wire.call_args.args[-1]["newClientOrderId"] != first_client_id
    balance_calls, mark_calls = balance.call_count, premium.call_count
    assert exchange.create_order(**{**entry, "side": "sell"}, reduceOnly=True)["id"] == "exit"
    assert (balance.call_count, premium.call_count) == (balance_calls, mark_calls)
    assert "newClientOrderId" not in wire.call_args.args[-1]
    with pytest.raises(OperationalException, match="not the configured shared wallet"):
        bridge.BinanceSharedMarginAdmission(
            exchange,
            {
                "ledger": str(tmp_path / "wrong.sqlite3"),
                "account_scope": shared.margin_account_scope("mainnet", "different-account"),
                "fee_buffer_bps": "5",
            },
        )
    exchange._api.urls["api"]["fapiPrivateV3"] = "https://demo-fapi.binance.com/fapi/v3"
    signed_reads = balance.call_count
    with pytest.raises(OperationalException, match="unapproved host"):
        bridge.BinanceSharedMarginAdmission(
            exchange,
            {"ledger": str(leo.path), "account_scope": leo.account_scope, "fee_buffer_bps": "5"},
        )
    assert balance.call_count == signed_reads


def test_freqtrade_route_exists_only_while_native_worker_active(shared_wallet):
    exchange, leo, entry = shared_wallet
    assert not leo.incumbent_hype_route_active()
    exchange.set_entry_routing_active(True)
    try:
        assert leo.incumbent_hype_route_active()
        exchange.set_entry_routing_active(True)
        with pytest.raises(EntryOrderDeferred, match="owned by Leo"):
            exchange.create_order(**{**entry, "pair": "HYPE/USDT:USDT"})
        assert not exchange._lev_prep.called
        assert not exchange._api.create_order.called
    finally:
        FreqtradeBot.process_stopped(SimpleNamespace(exchange=exchange, config={}))
    assert not leo.incumbent_hype_route_active()


def test_embedded_leo_starts_under_owned_route_and_stops_with_freqtrade(shared_wallet, monkeypatch):
    runtime = pytest.importorskip("leo_runtime")
    exchange, ledger, _ = shared_wallet
    started, finished = Event(), Event()

    def observe(*args):
        _, _, bound, _, stopped = args
        assert bound.incumbent_hype_route_active()
        started.set()
        if stopped.wait(3):
            assert not bound.incumbent_hype_route_active()
            finished.set()

    monkeypatch.setattr(runtime, "run_trading", observe)
    exchange._shared_usdm_entry = bridge.BinanceSharedMarginAdmission(
        exchange,
        {
            "ledger": str(ledger.path),
            "account_scope": ledger.account_scope,
            "fee_buffer_bps": 5,
            "leo_worker": {
                "credentials": str(ledger.path.with_name("credentials.json")),
                "journal": str(ledger.path.with_name("leo.sqlite3")),
            },
        },
    )
    try:
        exchange.set_entry_routing_active(True)
        assert started.wait(2)
        first = exchange._shared_usdm_entry._leo._thread
        exchange.set_entry_routing_active(True)
        assert exchange._shared_usdm_entry._leo._thread is first
    finally:
        FreqtradeBot.process_stopped(SimpleNamespace(exchange=exchange, config={}))
    assert finished.is_set()


@pytest.mark.parametrize(
    ("status", "ccxt_status", "quantity"),
    [
        ("CANCELED", "canceled", "0.5"),
        ("FILLED", "closed", "1"),
    ],
)
def test_native_terminal_fill_handoff_checks_signed_trades_and_wallet(
    shared_wallet, init_persistence, status, ccxt_status, quantity
):
    exchange, ledger, entry = shared_wallet
    pair = entry["pair"]
    wire = exchange._api.create_order
    wire.side_effect = [{"id": "569", "status": "open", "type": "limit"}, {"id": "570"}]
    exchange.create_order(**entry)
    client_id = wire.call_args.args[-1]["newClientOrderId"]
    clock = 1770000000000
    venue_order = exchange._api.fapiPrivateGetOrder.return_value = {
        "clientOrderId": client_id,
        "symbol": "BTCUSDT",
        "orderId": 569,
        "side": "BUY",
        "positionSide": "BOTH",
        "reduceOnly": False,
        "status": "NEW",
        "executedQty": "0",
    }
    with pytest.raises(EntryOrderDeferred, match="still has possible exposure"):
        exchange.create_order(**entry, initial_order=False)
    assert wire.call_count == 1
    venue_order.update(status=status, executedQty=quantity)
    exchange._api.fapiPrivateGetUserTrades.return_value = [
        {
            "symbol": "BTCUSDT",
            "orderId": 569,
            "side": "BUY",
            "positionSide": "BOTH",
            "buyer": True,
            "id": 1,
            "time": clock,
            "commissionAsset": "USDT",
            "maker": True,
            "qty": quantity,
            "price": "100",
            "commission": "0.02",
            "realizedPnl": "0",
        }
    ]
    account = {
        "assets": [{"asset": "USDT", "availableBalance": "75", "updateTime": clock}],
        "positions": [
            {
                "symbol": "BTCUSDT",
                "positionSide": "BOTH",
                "positionAmt": quantity,
                "initialMargin": "25",
                "updateTime": clock - 1,
            }
        ],
    }
    exchange._api.fapiPrivateV3GetAccount.return_value = account
    exchange._api.fapiPrivateV3GetBalance.return_value[0]["availableBalance"] = "75"
    with pytest.raises(EntryOrderDeferred, match="still has possible exposure"):
        exchange.create_order(**entry, initial_order=False)
    assert not exchange._api.fapiPrivateGetUserTrades.called

    trade = Trade(
        pair=pair,
        exchange="binance",
        stake_amount=25,
        fee_open=0,
        fee_close=0,
        amount=float(quantity),
        open_rate=100,
        open_date=dt_now(),
        is_open=True,
        trading_mode=TradingMode.FUTURES,
        leverage=2,
    )
    trade.orders.append(
        Order.parse_from_ccxt_object(
            {"id": "569", "symbol": pair, "status": "open", "amount": 1, "price": 100},
            pair,
            "buy",
            1,
            100,
        )
    )
    Trade.session.add(trade)
    Trade.commit()
    bot = SimpleNamespace(
        exchange=exchange,
        order_obj_or_raise=lambda _, order: order,
        handle_order_fee=Mock(),
        _update_trade_after_fill=lambda *_: trade,
        order_close_notify=Mock(),
    )
    ended = {
        "id": "569",
        "symbol": pair,
        "status": ccxt_status,
        "amount": 1,
        "filled": float(quantity),
        "average": 100,
        "side": "buy",
        "price": 100,
    }
    assert not FreqtradeBot.update_trade_state(bot, trade, "569", ended)
    assert ledger.pending_client_id("incumbent", "BTCUSDT") == client_id
    assert exchange._api.fapiPrivateV3GetAccount.called
    assert wire.call_count == 1

    account["positions"][0]["updateTime"] = clock
    exchange._api.fapiPrivateV3GetBalance.return_value[0]["availableBalance"] = "100"
    with pytest.raises(EntryOrderDeferred, match="still has possible exposure"):
        exchange.create_order(**entry, initial_order=False)
    exchange._api.fapiPrivateV3GetBalance.return_value[0]["availableBalance"] = "75"
    assert exchange.create_order(**entry, initial_order=False)["id"] == "570"
    assert wire.call_args.args[-1]["newClientOrderId"] != client_id
    assert ledger.pending_client_id("incumbent", "BTCUSDT") != client_id

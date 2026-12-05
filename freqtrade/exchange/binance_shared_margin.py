"""Reserve shared Binance USD-M wallet margin before an incumbent order is sent."""

import logging
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from pathlib import Path
from time import monotonic
from uuid import uuid4

import ccxt
from src.trading.connectors.binance.usdm import UsdMObservationError, assert_exchange_endpoints
from src.trading.connectors.binance.usdm_margin_reservations import (
    UsdMMarginReconciliation,
    UsdMSharedMarginReservations,
    verified_available_usdt,
    wallet_covers_usdm_fills,
)
from src.trading.connectors.binance.usdm_order_recovery import (
    UsdMLimitOrderRecovery,
    reconcile_usdm_limit_fills,
)

from freqtrade.enums import TradingMode
from freqtrade.exceptions import EntryOrderDeferred, OperationalException
from freqtrade.persistence import Order


logger = logging.getLogger(__name__)


def _decimal(value, *, allow_zero=False):
    try:
        number = Decimal(str(value))
    except InvalidOperation as error:
        raise OperationalException("Malformed Binance USD-M margin input") from error
    if not number.is_finite() or number < 0 or (not allow_zero and not number):
        raise OperationalException("Invalid Binance USD-M margin input")
    return number


class BinanceSharedMarginAdmission:
    """Bind the incumbent wire path to Leo's shared reservation database."""

    def __init__(self, exchange, settings):
        if exchange.trading_mode != TradingMode.FUTURES or exchange.get_proxy_coin() != "USDT":
            raise OperationalException("Shared margin admission requires Binance USDT futures")
        if exchange._config["dry_run"] or exchange._config.get("demo_trading"):
            raise OperationalException(
                "The configured shared margin entry path requires Binance mainnet"
            )
        required = {"ledger", "account_scope", "fee_buffer_bps"}
        if (
            not isinstance(settings, dict)
            or not required <= settings.keys()
            or settings.keys() - required - {"leo_worker"}
        ):
            raise OperationalException(
                "Expected a shared margin ledger, account scope and fee buffer"
            )
        try:
            assert_exchange_endpoints(exchange._api, include_order_query=True)
        except UsdMObservationError as error:
            raise OperationalException(str(error)) from error
        self.exchange = exchange
        self.fee_buffer = _decimal(settings["fee_buffer_bps"], allow_zero=True) / Decimal(10000)
        self.ledger = UsdMSharedMarginReservations(
            Path(settings["ledger"]).resolve(), settings["account_scope"], "mainnet"
        )
        self._hype_route = None
        self._available_margin()
        self._leo = None
        self._nfi_reserve = None
        self._publish_leo_reserve = False
        if "leo_worker" in settings:
            from leo_runtime import EmbeddedLeo

            worker = settings["leo_worker"]
            self._publish_leo_reserve = worker.get("full_grid_budget", False)
            if self._publish_leo_reserve:
                self._leo = EmbeddedLeo(worker, self.ledger, read_nfi_reserve=self._read_nfi_reserve)
            else:
                self._leo = EmbeddedLeo(worker, self.ledger)

    def publish_nfi_reserve(self, trades, free_stake, total_stake, slots) -> None:
        if not self._publish_leo_reserve:
            return
        # NFI has handled its exits, additions and first entries by this point.
        # The signed wallet already reflects existing positions and open orders.
        try:
            pending_entry = Decimal(0)
            dca = Decimal(0)
            for trade in trades:
                if self.exchange.markets[trade.pair]["id"] == "HYPEUSDT":
                    raise ValueError("NFI still owns a HYPE position")
                first_fills = trade.select_filled_orders(trade.entry_side)
                if first_fills:
                    dca += _decimal(first_fills[0].stake_amount_filled)
                elif trade.amount > 0:
                    raise ValueError("NFI has incomplete first-fill evidence")
            if len(trades) < slots:
                pending_entry = min(
                    _decimal(max(free_stake, 0), allow_zero=True),
                    _decimal(total_stake, allow_zero=True) * Decimal("1.25") / slots,
                )
            self._nfi_reserve = (monotonic(), pending_entry + dca)
        except (ArithmeticError, KeyError, OperationalException, ValueError):
            self._nfi_reserve = None
            logger.warning("No current NFI reserve available for Leo")

    def _read_nfi_reserve(self) -> Decimal | None:
        snapshot = self._nfi_reserve
        if snapshot is None or monotonic() - snapshot[0] >= 300:
            return None
        return snapshot[1]

    def set_hype_routing_active(self, active: bool) -> None:
        if active and self._hype_route is None:
            route = self.ledger.hold_incumbent_hype_route()
            try:
                route.__enter__()
            except (ImportError, OSError, UsdMObservationError) as error:
                raise OperationalException(
                    f"Could not activate the shared Binance HYPE route: {error}"
                ) from error
            self._hype_route = route
        elif not active and self._hype_route is not None:
            self._nfi_reserve = None
            route, self._hype_route = self._hype_route, None
            route.__exit__(None, None, None)
            if self._leo is not None:
                self._leo.stop()
        if active and self._leo is not None:
            self._leo.start()

    def _available_margin(self):
        try:
            return verified_available_usdt(
                self.exchange._api.fapiPrivateGetAccountConfig(),
                self.exchange._api.fapiPrivateV3GetBalance(),
                self.ledger.account_scope,
                self.ledger.environment,
            )
        except UsdMObservationError as error:
            raise OperationalException(str(error)) from error

    def check_route(self, pair, ordertype):
        market = self.exchange.markets[pair]
        if market.get("id") == "HYPEUSDT":
            raise EntryOrderDeferred("HYPEUSDT entries are owned by Leo in the shared wallet")
        if market.get("settle") != "USDT" or market.get("linear") is not True:
            raise OperationalException("Shared margin requires a linear USDT-margined contract")
        if ordertype != "limit":
            raise EntryOrderDeferred("Shared margin requires a bounded USD-M entry limit")
        return market["id"]

    def reconcile_before_increase(self, pair, ordertype):
        symbol = self.check_route(pair, ordertype)
        try:
            pending = self.ledger.pending_client_id("incumbent", symbol)
            if pending is not None and not self.reconcile_terminal(pair, pending):
                raise EntryOrderDeferred("The reserved Binance order still has possible exposure")
        except (UsdMObservationError, OperationalException, ccxt.BaseError) as error:
            # A missing order or an unavailable read is still an ambiguous submission.
            raise EntryOrderDeferred(
                "The previous Binance order is awaiting wallet reconciliation"
            ) from error

    def prepare(self, pair, ordertype, side, amount, price, params, leverage):
        symbol = self.check_route(pair, ordertype)
        if price is None or side not in {"buy", "sell"}:
            raise EntryOrderDeferred("Shared margin requires a priced USD-M entry")
        if "clientOrderId" in params or "newClientOrderId" in params:
            raise OperationalException(
                "The shared margin entry already has a client order identity"
            )
        quote = self.exchange._api.fapiPublicGetPremiumIndex({"symbol": symbol})
        if not isinstance(quote, dict) or quote.get("symbol") != symbol:
            raise OperationalException("The Binance mark price belongs to a different symbol")
        mark = _decimal(quote.get("markPrice"))
        rate = _decimal(price)
        quantity = _decimal(self.exchange._contracts_to_amount(pair, amount))
        level = _decimal(leverage).to_integral_value(rounding=ROUND_FLOOR)
        if not level:
            raise OperationalException("The effective Binance leverage must be at least one")
        direction = 1 if side == "buy" else -1
        initial_margin = quantity * rate / level
        opening_loss = quantity * max(Decimal(0), direction * (rate - mark))
        buffered_fees = quantity * max(rate, mark) * self.fee_buffer
        client_id = f"nf-{uuid4().hex}"
        try:
            claimed = self.ledger.reserve(
                client_id,
                "incumbent",
                symbol,
                initial_margin + opening_loss + buffered_fees,
                self._available_margin,
            )
        except UsdMObservationError as error:
            raise EntryOrderDeferred(str(error)) from error
        if not claimed:
            raise EntryOrderDeferred(
                "The previous client order must be reconciled before another submission"
            )
        return {**params, "newClientOrderId": client_id}

    def reconcile_observed_terminal(self, pair: str, order_id: str) -> None:
        symbol = self.exchange.markets[pair]["id"]
        try:
            pending = self.ledger.pending_client_id("incumbent", symbol)
            if pending is not None:
                self.reconcile_terminal(pair, pending, expected_order_id=order_id)
        except (UsdMObservationError, OperationalException, ccxt.BaseError) as error:
            logger.warning(
                "%s shared margin is awaiting a wallet read (%s)", pair, type(error).__name__
            )

    def reconcile_terminal(
        self, pair: str, client_id: str, *, expected_order_id: str | None = None
    ) -> bool:
        """Hand off a terminal order's reservation once native and venue state agree."""
        symbol = self.exchange.markets[pair]["id"]
        order = self.exchange._api.fapiPrivateGetOrder(
            {"symbol": symbol, "origClientOrderId": client_id}
        )
        if (
            not isinstance(order, dict)
            or order.get("clientOrderId") != client_id
            or order.get("symbol") != symbol
            or (expected_order_id is not None and str(order.get("orderId")) != expected_order_id)
            or order.get("status")
            not in {"CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED", "FILLED"}
        ):
            return False
        executed = _decimal(order.get("executedQty"), allow_zero=True)
        if order["status"] == "FILLED" and not executed:
            return False
        if executed:
            if not self._terminal_fills_reflected(pair, order, executed):
                return False
        else:
            self._available_margin()
        self.ledger.reconcile(
            "incumbent",
            UsdMMarginReconciliation(
                self.ledger.account_scope,
                self.ledger.environment,
                client_id,
                symbol,
                "margin_visible_in_wallet" if executed else "terminal_without_exposure",
            ),
        )
        return True

    def _terminal_fills_reflected(self, pair: str, order: dict, executed: Decimal) -> bool:
        broker_id, side = order.get("orderId"), order.get("side")
        if (
            type(broker_id) is not int
            or broker_id <= 0
            or side not in {"BUY", "SELL"}
            or order.get("reduceOnly") is not False
            or order.get("positionSide") != "BOTH"
        ):
            return False
        native = Order.order_by_id(str(broker_id), pair)
        if (
            native is None
            or native.ft_is_open
            or native.ft_order_side != side.lower()
            or native.trade.entry_side != side.lower()
            or _decimal(native.safe_filled, allow_zero=True) != executed
        ):
            return False
        symbol = order["symbol"]
        trades = self.exchange._api.fapiPrivateGetUserTrades(
            {"symbol": symbol, "orderId": broker_id, "limit": 1000}
        )
        fills = reconcile_usdm_limit_fills(
            {"symbol": symbol, "side": side},
            UsdMLimitOrderRecovery(order["status"], broker_id, executed, Decimal(0)),
            {},
            trades,
        )
        quantity = (
            _decimal(native.trade.amount, allow_zero=True) * (1 if side == "BUY" else -1)
            if native.trade.is_open
            else Decimal(0)
        )
        return wallet_covers_usdm_fills(
            self.exchange._api.fapiPrivateV3GetAccount(),
            symbol,
            quantity,
            max(fill.timestamp_ms for fill in fills),
            self._available_margin(),
        )

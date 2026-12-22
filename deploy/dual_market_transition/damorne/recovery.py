"""Resolve a known one-way USD-M limit order after an uncertain response."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re


class UsdMObservationError(ValueError):
    pass


_OPEN = {"NEW", "PARTIALLY_FILLED"}
_TERMINAL = {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"}
ORDER_FILL_QUERY_LIMIT = 1000


@dataclass(frozen=True)
class UsdMLimitOrderRecovery:
    status: str
    broker_order_id: int | None
    unreconciled_fill_quantity: Decimal
    remaining_reduction_reservation: Decimal

    @property
    def can_release_order(self) -> bool:
        """Release the old order only after terminal status and reconciled fills."""
        return self.status in _TERMINAL and self.unreconciled_fill_quantity == 0


@dataclass(frozen=True)
class UsdMLimitFill:
    symbol: str
    broker_order_id: int
    trade_id: int
    timestamp_ms: int
    quantity: Decimal
    price: Decimal
    commission: Decimal
    commission_asset: str
    realized_pnl: Decimal
    maker: bool


@dataclass(frozen=True)
class UsdMLimitOrderFillEvidence:
    recovery: UsdMLimitOrderRecovery
    new_fills: tuple[UsdMLimitFill, ...]


def reconcile_usdm_limit_fills(
    intent: Mapping[str, str],
    recovery: UsdMLimitOrderRecovery,
    recorded_fills: Mapping[int, UsdMLimitFill],
    response: object,
) -> tuple[UsdMLimitFill, ...]:
    """Return owned account trades still absent from the durable record."""
    if not isinstance(response, list) or len(response) > ORDER_FILL_QUERY_LIMIT:
        raise UsdMObservationError("Unexpected Binance account trades response")
    fills = {}
    symbol, side = intent["symbol"], intent["side"]
    for row in response:
        if (
            not isinstance(row, Mapping)
            or row.get("symbol") != symbol
            or row.get("positionSide") != "BOTH"
            or row.get("side") != side
            or row.get("buyer") is not (side == "BUY")
            or type(row.get("orderId")) is not int
            or row["orderId"] != recovery.broker_order_id
        ):
            raise UsdMObservationError("Binance trade does not belong to the recovered order")
        identifier, timestamp, asset, maker = (
            row.get(key) for key in ("id", "time", "commissionAsset", "maker")
        )
        if (
            type(identifier) is not int
            or identifier < 0
            or type(timestamp) is not int
            or timestamp <= 0
            or not isinstance(asset, str)
            or not asset
            or type(maker) is not bool
        ):
            raise UsdMObservationError("Binance trade identity or execution metadata is invalid")
        quantity, price = (nonnegative_decimal(row.get(key)) for key in ("qty", "price"))
        if not quantity or not price:
            raise UsdMObservationError("Binance trade quantity and price must be positive")
        fill = UsdMLimitFill(
            symbol,
            row["orderId"],
            identifier,
            timestamp,
            quantity,
            price,
            _finite_decimal(row.get("commission")),
            asset,
            _finite_decimal(row.get("realizedPnl")),
            maker,
        )
        if fills.setdefault(identifier, fill) != fill:
            raise UsdMObservationError("Conflicting Binance trades share one trade ID")

    if any(fills.get(key) != fill for key, fill in recorded_fills.items()):
        raise UsdMObservationError("Binance trade readback omits or changes a durable fill")
    new_fills = tuple(
        sorted(
            (fill for key, fill in fills.items() if key not in recorded_fills),
            key=lambda fill: (fill.timestamp_ms, fill.trade_id),
        )
    )
    if (
        sum((fill.quantity for fill in new_fills), Decimal(0))
        != recovery.unreconciled_fill_quantity
    ):
        raise UsdMObservationError(
            "Binance account trades do not cover the order's reported execution quantity"
        )
    return new_fills


def reconcile_usdm_limit_order(
    intent: Mapping[str, str],
    reconciled_fill_quantity: Decimal,
    snapshot: Mapping[str, object] | None,
    *,
    known_order_id: int | None = None,
) -> UsdMLimitOrderRecovery:
    """Compare an intent with Binance's query-by-client-ID response.

    A missing response represents unknown state, including the exchange returning
    order not found. The reconciled quantity comes from durable fill/account
    reconciliation. The response's executed quantity alone cannot advance it.
    """
    quantity = nonnegative_decimal(intent.get("quantity"))
    price = nonnegative_decimal(intent.get("price"))
    confirmed = nonnegative_decimal(reconciled_fill_quantity)
    reduction_flag = intent.get("reduceOnly", "false")
    symbol, client_id = intent.get("symbol"), intent.get("newClientOrderId")
    if (
        intent.get("type") != "LIMIT"
        or intent.get("positionSide") != "BOTH"
        or intent.get("side") not in {"BUY", "SELL"}
        or reduction_flag not in {"true", "false"}
        or not isinstance(symbol, str)
        or not re.fullmatch(r"[A-Z0-9_]{1,30}", symbol)
        or not isinstance(client_id, str)
        or not re.fullmatch(r"[.A-Za-z0-9:/_-]{1,36}", client_id)
        or quantity == 0
        or price == 0
        or confirmed > quantity
    ):
        raise UsdMObservationError(
            "Expected a known one-way USD-M limit order and coherent audited fills"
        )
    if known_order_id is not None and (type(known_order_id) is not int or known_order_id <= 0):
        raise UsdMObservationError("Recorded broker order identifier is invalid")
    reduction = reduction_flag == "true"
    reservation = quantity - confirmed if reduction else Decimal(0)
    if snapshot is None:
        return UsdMLimitOrderRecovery("UNKNOWN", known_order_id, Decimal(0), reservation)

    if any(
        snapshot.get(field) != intent[field] for field in ("symbol", "positionSide", "side", "type")
    ):
        raise UsdMObservationError("Binance order fields disagree with the recorded limit order")
    if "timeInForce" in intent and snapshot.get("timeInForce") != intent["timeInForce"]:
        raise UsdMObservationError(
            "Binance order time in force disagrees with the recorded limit order"
        )
    if (
        snapshot.get("clientOrderId") != client_id
        or snapshot.get("reduceOnly") is not reduction
        or nonnegative_decimal(snapshot.get("origQty")) != quantity
        or nonnegative_decimal(snapshot.get("price")) != price
    ):
        raise UsdMObservationError(
            "Binance order identity, quantity or price disagrees with the recorded order"
        )
    order_id = snapshot.get("orderId")
    if (
        type(order_id) is not int
        or order_id <= 0
        or (known_order_id is not None and order_id != known_order_id)
    ):
        raise UsdMObservationError("Binance broker order identifier is invalid or unexpected")

    status = snapshot.get("status")
    executed = nonnegative_decimal(snapshot.get("executedQty"))
    if not isinstance(status, str) or status not in _OPEN | _TERMINAL:
        raise UsdMObservationError("Binance order status is unrecognized")
    if (
        not confirmed <= executed <= quantity
        or (status in {"NEW", "REJECTED"} and executed != 0)
        or (status == "PARTIALLY_FILLED" and executed == 0)
        or (status == "FILLED") != (executed == quantity)
    ):
        raise UsdMObservationError("Binance order status and cumulative executions are incoherent")

    missing_fills = executed - confirmed
    if status in _TERMINAL and not missing_fills:
        reservation = Decimal(0)
    return UsdMLimitOrderRecovery(status, order_id, missing_fills, reservation)


def nonnegative_decimal(value: object) -> Decimal:
    """Parse a Binance numeric value without rounding it to a trading lot."""
    number = _finite_decimal(value)
    if number < 0:
        raise UsdMObservationError("Binance order has an invalid numeric field")
    return number


def _finite_decimal(value: object) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation as error:
        raise UsdMObservationError("Binance has an invalid numeric field") from error
    if not number.is_finite():
        raise UsdMObservationError("Binance has an invalid numeric field")
    return number

"""Build the NFI loss-budget marks from observed Binance settlement data."""

from dataclasses import dataclass
from decimal import Decimal

import pandas as pd

from freqtrade.exchange.binance import BinanceFundingHistory, BinanceMarginObservation
from freqtrade.persistence import Trade

from .first_rebuy_forward_marks import STEP, freeze_inventory, utc_clock
from .first_rebuy_live_account_audit import amount, reconcile_wallet_inventory


LEO_PAIR = "HYPE/USDT:USDT"
LEO_SYMBOL = "HYPEUSDT"


@dataclass(frozen=True)
class LiveCampaign:
    trade_id: int
    pair: str
    opened: pd.Timestamp
    signed_quantity: Decimal
    entry_price: Decimal
    exit_fee: Decimal
    booked_usdt: Decimal

    @property
    def key(self):
        return self.trade_id, self.pair, self.opened


@dataclass(frozen=True)
class LiveWalletMark:
    clock: pd.Timestamp
    marked_equity_usdt: float
    positions: tuple[tuple[LiveCampaign, float], ...]


@dataclass(frozen=True)
class LiveWalletBasis:
    clock: pd.Timestamp
    wallet_balance: Decimal
    campaigns: tuple[LiveCampaign, ...]


@dataclass(frozen=True)
class LeoWalletInventory:
    opening_order_id: int
    opened: pd.Timestamp
    quantity: Decimal
    exit_fee: Decimal
    booked_usdt: Decimal


def _reconcile_executions(trade, executions, before_ms):
    settled = trade.select_filled_orders()
    orders = {o.order_id: o for o in settled}
    if not orders or len(orders) != len(settled):
        raise ValueError("Native campaign requires unique settled order IDs")
    quantities = dict.fromkeys(orders, Decimal(0))
    symbol = trade.pair.split(":", 1)[0].replace("/", "")
    first_time = before_ms
    booked = Decimal(0)
    seen = set()
    for row in executions:
        order_id = str(row["orderId"])
        if order_id not in orders or row["symbol"] != symbol or row["positionSide"] != "BOTH":
            raise ValueError("Execution does not belong to the native campaign")
        order = orders[order_id]
        side = trade.entry_side if order.ft_order_side == trade.entry_side else trade.exit_side
        clock = int(str(row["time"]))
        execution_id = int(str(row["id"]))
        quantity = amount(row, "qty")
        realized = amount(row, "realizedPnl")
        if (
            execution_id in seen
            or row["side"].lower() != side
            or row["commissionAsset"] != "USDT"
            or not 0 < clock < before_ms
            or quantity <= 0
            or (side == trade.entry_side and realized != 0)
        ):
            raise ValueError("Execution has an invalid side, fee asset, timestamp or identity")
        seen.add(execution_id)
        quantities[order_id] += quantity
        booked += realized - amount(row, "commission")
        if side == trade.entry_side:
            first_time = min(first_time, clock)
    if any(quantities[key] != Decimal(str(order.safe_filled)) for key, order in orders.items()):
        raise ValueError("Venue execution amounts do not match all native filled orders")
    return booked, first_time


def _booked_funding(history: BinanceFundingHistory, pair: str, opened_ms: int, before_ms: int):
    if (
        not isinstance(history, BinanceFundingHistory)
        or history.pair != pair
        or not history.start_ms <= opened_ms < history.end_ms == before_ms
    ):
        raise ValueError("Funding history does not cover the complete campaign before this mark")
    result = Decimal(0)
    transactions = set()
    for payment in history.payments:
        if (
            not payment.amount_usdt.is_finite()
            or payment.transaction_id in transactions
            or not history.start_ms <= payment.booked_ms < before_ms
            or payment.booked_ms == opened_ms
        ):
            raise ValueError(
                "Funding receipt is duplicate, outside the window or on the opening time"
            )
        transactions.add(payment.transaction_id)
        if payment.booked_ms > opened_ms:
            result += payment.amount_usdt
    return result


def reconcile_live_campaign(trade: Trade, bucket, risk, executions, funding):
    """Resolve a prior bucket's settled inventory and realized cash from matched receipts."""
    clock = utc_clock(bucket)
    if clock != clock.floor(STEP):
        raise ValueError("A live campaign basis requires a five-minute boundary")
    before_ms = clock.value // 1_000_000
    inventory = freeze_inventory(trade, clock)
    if inventory is None:
        raise ValueError("Expected a settled native inventory at the mark boundary")
    symbol = trade.pair.split(":", 1)[0].replace("/", "")
    quantity = amount(risk, "positionAmt")
    average_price = amount(risk, "entryPrice")
    if (
        risk["symbol"] != symbol
        or risk["positionSide"] != "BOTH"
        or risk["marginAsset"] != "USDT"
        or not 0 < int(risk["updateTime"]) < before_ms
        or average_price <= 0
        or quantity != Decimal(str(inventory.amount)) * (-1 if inventory.is_short else 1)
    ):
        raise ValueError("Venue risk snapshot does not match settled native inventory")

    booked, opened_ms = _reconcile_executions(trade, executions, before_ms)
    if pd.Timestamp(opened_ms, unit="ms", tz="UTC").floor(STEP) != inventory.opened.floor(STEP):
        raise ValueError("The venue and native opening fills fall in different five-minute buckets")
    booked += _booked_funding(funding, trade.pair, opened_ms, before_ms)
    return LiveCampaign(
        inventory.trade_id,
        trade.pair,
        inventory.opened,
        quantity,
        average_price,
        Decimal(str(inventory.fee_close)),
        booked,
    )


def mark_live_wallet(bucket, decision, venue_wallet_balance, campaigns, marks):
    """Value an independently observed pre-fill wallet at the preceding completed mark."""
    clock = utc_clock(bucket)
    if utc_clock(decision).floor(STEP) - STEP != clock:
        raise ValueError("The loss budget requires the immediately preceding five-minute mark")
    nav = Decimal(str(venue_wallet_balance))
    if not nav.is_finite():
        raise ValueError("Invalid settled Binance wallet balance")
    valued = {}
    for trade in campaigns:
        if trade.pair in valued or trade.opened >= clock:
            raise ValueError("Wallet basis contains duplicate or future campaign inventory")
        price = marks(trade.pair, clock)
        if price is None:
            return None
        mark = Decimal(str(price))
        if not mark.is_finite() or mark <= 0:
            raise ValueError("Invalid live mark price")
        unrealized = trade.signed_quantity * (mark - trade.entry_price)
        close_reserve = abs(trade.signed_quantity) * mark * trade.exit_fee
        # The venue wallet balance already includes booked campaign cash.
        nav += unrealized - close_reserve
        valued[trade.pair] = (trade, float(trade.booked_usdt + unrealized - close_reserve))
    if not nav.is_finite() or nav <= 0:
        raise ValueError("Invalid marked live account equity")
    return LiveWalletMark(clock, float(nav), tuple(valued.values()))


def capture_live_wallet(
    bucket, observation: BinanceMarginObservation, trades, executions, funding,
    *, leo_inventory: LeoWalletInventory | None = None,
) -> LiveWalletBasis:
    """Bind margin observations to a five-minute boundary before any same-bucket cash events."""
    clock = utc_clock(bucket)
    start = clock.value // 1_000_000
    end = (clock + STEP).value // 1_000_000
    if clock != clock.floor(STEP) or not start <= observation.start_ms <= observation.end_ms < end:
        raise ValueError("Margin observation does not fit the requested five-minute bucket")
    asset = next((row for row in observation.account["assets"] if row["asset"] == "USDT"), None)
    if asset is None or not 0 < int(asset["updateTime"]) < start:
        raise ValueError("USDT wallet lacked a verified balance update before the mark boundary")
    trades = tuple(trades)
    ledger = [{"pair": t.pair, "amount": t.amount, "is_short": t.is_short} for t in trades]
    if leo_inventory is not None:
        if (any(t.pair == LEO_PAIR for t in trades) or not leo_inventory.quantity.is_finite()
                or leo_inventory.quantity <= 0):
            raise ValueError("Expected separate, positive Leo inventory in the shared wallet")
        ledger.append({"pair": LEO_PAIR, "amount": leo_inventory.quantity, "is_short": False})
    # The actual mark is applied from the prior candle after capture. The account and
    # position-risk endpoints' current PnL and mark values can be updated independently.
    wallet, _, live_risk, _ = reconcile_wallet_inventory(
        observation.account, observation.position_risk, ledger
    )
    campaigns = tuple(
        reconcile_live_campaign(
            trade,
            clock,
            live_risk[trade.pair.split(":", 1)[0].replace("/", "")],
            executions[trade.id],
            funding[trade.id],
        )
        for trade in trades
    )
    if leo_inventory is not None:
        risk = live_risk[LEO_SYMBOL]
        if not 0 < int(risk["updateTime"]) < start or leo_inventory.opened >= clock:
            raise ValueError("Leo inventory lacks a signed update before the mark boundary")
        campaigns += (LiveCampaign(
            leo_inventory.opening_order_id, LEO_PAIR, leo_inventory.opened,
            leo_inventory.quantity, amount(risk, "entryPrice"),
            leo_inventory.exit_fee, leo_inventory.booked_usdt,
        ),)
    return LiveWalletBasis(clock, wallet, campaigns)

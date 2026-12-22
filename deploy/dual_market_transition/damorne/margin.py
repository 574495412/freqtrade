"""Reserve only the released incumbent SOXL slot in Leo's existing wallet ledger."""

from decimal import Decimal as D
from .executor import SYMBOL, FUTURES_CAP


def amount(x):
    n = D(str(x))
    if not n.is_finite() or n < 0:
        raise ValueError("invalid margin")
    return n


class SharedSlot:
    def __init__(self, ledger, available, leo_floor, cutover, evidence):
        if ledger.environment != "mainnet" or not ledger.account_scope:
            raise ValueError("missing verified wallet")
        self.ledger = ledger
        self.available = available
        self.leo_floor = leo_floor
        self.cutover = cutover
        self.evidence = evidence

    @classmethod
    def from_worker(cls, pid, available, leo_floor, cutover):
        from .settings import identity
        from src.trading.connectors.binance.usdm_margin_reservations import (
            UsdMSharedMarginReservations,
            UsdMMarginReconciliation,
        )

        scope, path = identity(pid, require_clear=False)

        def released():
            from ..inspect_both import report

            before = report("futures")
            if before["pid"] != pid or before["open_trades"] or before["open_orders"]:
                return False
            if identity(pid, require_clear=False) != (scope, path):
                return False
            return cutover() is True

        return cls(
            UsdMSharedMarginReservations(path, scope, "mainnet"),
            available,
            leo_floor,
            released,
            UsdMMarginReconciliation,
        )

    def acquire(self, q, x, remaining):
        if (
            q["symbol"] != SYMBOL
            or q["reduceOnly"] != "false"
            or not q["newClientOrderId"].startswith("dm686-")
            or not x.isolated
            or not x.nfi_cutover_confirmed
            or self.cutover() is not True
        ):
            raise ValueError("not the released SOXL slot")
        mark, px, qty = map(amount, (x.mark, q["price"], q["quantity"]))
        if not min(mark, px, qty) > 0 or type(x.leverage) != int or not 1 <= x.leverage <= 25:
            raise ValueError("invalid order economics")
        opening_loss = max(D(0), (px - mark) if q["side"] == "BUY" else (mark - px)) * qty
        need = opening_loss + qty * max(mark, px) * (1 / D(x.leverage) + 2 * amount(x.fee_rate))
        cap = (
            min(FUTURES_CAP, amount(x.equity))
            - amount(x.initial_margin)
            - amount(x.reserved_open_margin)
        )
        if need > min(amount(remaining), cap, amount(x.available)):
            raise ValueError("margin including opening loss too large")
        floor = amount(self.leo_floor())
        if floor <= 0:
            raise ValueError("no protected Leo allocation")

        def read():
            if self.cutover() is not True:
                raise ValueError("incumbent active")
            return amount(self.available())

        if not self.ledger.reserve(
            q["newClientOrderId"], "incumbent", SYMBOL, need, read, minimum_unreserved=floor
        ):
            raise ValueError("already reserved")

    def settle(self, key, executor, wallet_visible):
        q, state, _ = executor.book._intent(key)
        if (
            not key.startswith("dm686-")
            or q["reduceOnly"] != "false"
            or state not in ("FILLED", "CANCELED", "EXPIRED", "REJECTED")
            or executor.book.unresolved()
            or self.ledger.pending_client_id("incumbent", SYMBOL) != key
        ):
            raise ValueError("unreconciled SOXL")
        fills = executor.book.fills(key)
        if (
            fills
            and wallet_visible(executor.position(), max(f.timestamp_ms for f in fills.values()))
            is not True
        ):
            raise ValueError("wallet not updated")
        outcome = "margin_visible_in_wallet" if fills else "terminal_without_exposure"
        self.ledger.reconcile(
            "incumbent", self.evidence(self.ledger.account_scope, "mainnet", key, SYMBOL, outcome)
        )

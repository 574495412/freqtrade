"""Read only. Check actual Leo journal and signed HYPE orders before replacing its runtime."""
import os
import sqlite3
from decimal import Decimal
from pathlib import Path
from contextlib import closing

PREFIX = "FREQTRADE__EXCHANGE__SHARED_USDM_MARGIN__LEO_WORKER__"


def check():
    from leo_runtime import read_venue
    from src.trading.connectors.binance import sdk
    from src.trading.connectors.binance.usdm_grid_journal import UsdMGridJournal, UsdMOwnedLimitOrder
    from freqtrade.request_guard_http import configured_guard

    guard = configured_guard()
    if guard is None or guard.cooldown_delay() > 0:
        raise RuntimeError("shared guard unavailable")
    grid = Path(os.environ[PREFIX + "JOURNAL"])
    key = Path(os.environ[PREFIX + "CREDENTIALS"])
    with closing(sqlite3.connect(grid.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        qty, revision = UsdMGridJournal._state(db)
        symbol, = db.execute("SELECT symbol FROM grid_state WHERE singleton=1").fetchone()
        if symbol != "HYPEUSDT":
            raise RuntimeError("unexpected route")
        orders = [
            UsdMGridJournal._order(db, row[0])
            for row in db.execute("SELECT client_id FROM orders WHERE released=0")
        ]
        if any(o.status not in ("NEW", "PARTIALLY_FILLED") or o.broker_order_id is None
               or o.cancel_requested_at_ms is not None for o in orders):
            raise RuntimeError("pending receipt")
        owned = [UsdMOwnedLimitOrder(o.intent, o.broker_order_id, o.executed) for o in orders]
        if qty and sum((o.reserved_reduction for o in orders if o.intent["side"] == "SELL"),
                       Decimal(0)) != qty:
            raise RuntimeError("missing resting reduction")
        if not qty and orders:
            raise RuntimeError("entry pending")
        db.commit()
        _, venue, scope, _ = read_venue(key)
        if tuple(db.execute("SELECT account_scope,environment FROM shared_margin_binding WHERE singleton=1").fetchone()) != (scope, "mainnet"):
            raise RuntimeError("wallet mismatch")
        if guard.cooldown_delay():
            raise RuntimeError("cooldown")
        sdk._confirm_usdm_grid_startup(venue, symbol, qty, owned, None, True, None)
        if UsdMGridJournal._state(db) != (qty, revision) or guard.cooldown_delay():
            raise RuntimeError("state changed")
        print("HYPE_SIGNED_MATCH", "covered" if qty else "flat", len(orders))


if __name__ == "__main__":
    try:
        check()
    except Exception as exc:
        import traceback
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        print(type(exc).__name__, Path(frame.filename).name, frame.lineno, getattr(exc, "changed", ()))
        raise SystemExit(1) from None

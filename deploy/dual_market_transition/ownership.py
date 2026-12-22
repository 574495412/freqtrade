"""Check ownership by exact journal identifiers without exporting them."""

from contextlib import closing
from decimal import Decimal
from pathlib import Path
import sqlite3


def reconcile(journal, positions, orders):
    with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("BEGIN")
        sym, qty = db.execute("SELECT symbol,quantity FROM grid_state WHERE singleton=1").fetchone()
        ids = {
            (a, str(b))
            for a, b in db.execute("SELECT client_id,broker_order_id FROM orders WHERE released=0")
        }
    active = [
        (p["symbol"], Decimal(p["positionAmt"])) for p in positions if Decimal(p["positionAmt"])
    ]
    actual = {(x["clientOrderId"], str(x["orderId"])) for x in orders}
    return dict(
        hype=sym == "HYPEUSDT",
        position=active == ([(sym, Decimal(qty))] if Decimal(qty) else []),
        orders=ids == actual
        and len(actual) == len(orders)
        and all(x["symbol"] == sym for x in orders),
    )


def observe(pid, account, orders):
    name = b"FREQTRADE__EXCHANGE__SHARED_USDM_MARGIN__LEO_WORKER__JOURNAL="
    items = (Path("/proc") / str(pid) / "environ").read_bytes().split(b"\0")
    (value,) = [x[len(name) :] for x in items if x.startswith(name)]
    p = Path(value.decode()).resolve(strict=True)
    if not p.is_relative_to("/opt/freqtrade/user_data/deployment") or not p.is_file():
        raise ValueError()
    return reconcile(p, account["positions"], orders)

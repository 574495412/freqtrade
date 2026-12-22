"""Local pre-dispatch interlock. No networking or order submission."""

from dataclasses import dataclass
from decimal import Decimal as D
import json, sqlite3
from .oneway_orders import translate, value


@dataclass(frozen=True)
class Snapshot:
    symbol: str
    position: D
    reserved_close: D
    initial_margin: D
    reserved_open_margin: D
    available: D
    equity: D
    mark: D
    leverage: int
    isolated: bool
    one_way: bool
    reconciled: bool
    feed_ok: bool
    nfi_cutover_confirmed: bool
    account_time_ms: int
    fee_rate: D
    open_ids: frozenset = frozenset()


class Journal:
    def __init__(self, path, namespace):
        self.namespace = namespace
        self.db = sqlite3.connect(path, timeout=3, isolation_level=None)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS intents
            (id TEXT PRIMARY KEY, decision TEXT NOT NULL, expiry INTEGER NOT NULL,
            state TEXT NOT NULL, observed INTEGER NOT NULL)""")

    def stage(self, event, snapshot, now, *, reserve=None):
        x = snapshot
        if x.symbol != "SOXLUSDT" or not x.one_way or not x.reconciled or x.account_time_ms != now:
            raise ValueError("unconfirmed account")
        order = translate(
            event,
            namespace=self.namespace,
            signed_position=x.position,
            outstanding_reductions=x.reserved_close,
            mark=x.mark,
            now_ms=now,
        )
        params = order.params
        if not order.reducing:
            if not (x.nfi_cutover_confirmed and x.isolated and x.feed_ok):
                raise ValueError("new exposure not admitted")
            if not isinstance(x.leverage, int) or not 1 <= x.leverage <= 25:
                raise ValueError("leverage")
            used, reserved, fee = map(value, (x.initial_margin, x.reserved_open_margin, x.fee_rate))
            if min(used, reserved, fee) < 0:
                raise ValueError("invalid reserve")
            notional = max(value(x.mark), value(params["price"])) * value(params["quantity"])
            need = notional * (1 / D(x.leverage) + 2 * fee)
            if need > min(value(x.available), min(D(200), value(x.equity)) - used - reserved):
                raise ValueError("insufficient allocated margin")
        key = params["newClientOrderId"]
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if self.db.execute("SELECT 1 FROM intents WHERE state='uncertain' LIMIT 1").fetchone():
                raise ValueError("reconcile uncertain order first")
            working = dict(
                self.db.execute(
                    "SELECT id,decision FROM intents WHERE state IN ('NEW','PARTIALLY_FILLED')"
                )
            )
            if set(working) != set(x.open_ids):
                raise ValueError("working order mismatch")
            for raw in working.values():
                old = json.loads(raw)
                if old["reduceOnly"] == "false":
                    if (
                        x.reserved_open_margin <= 0
                        or old["side"] != params["side"]
                        or order.reducing
                    ):
                        raise ValueError("clear outstanding entry before switching")
                elif x.reserved_close <= 0 or not order.reducing:
                    raise ValueError("clear outstanding reduction before adding")
            if self.db.execute("SELECT 1 FROM intents WHERE id=?", (key,)).fetchone():
                raise ValueError("duplicate decision")
            self.db.execute(
                "INSERT INTO intents VALUES (?,?,?,?,?)",
                (key, json.dumps(params, sort_keys=True), order.cancel_ms, "uncertain", now),
            )
            if reserve is not None and not order.reducing:
                reserve(params)
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        return order

    def observe(self, key, status, now):
        if status not in ("NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "REJECTED"):
            raise ValueError("unknown exchange status")
        cur = self.db.execute(
            """UPDATE intents SET state=?,observed=? WHERE id=? AND observed<=?
              AND (state IN ('uncertain','NEW') OR (state='PARTIALLY_FILLED' AND ?!='NEW'))""",
            (status, now, key, now, status),
        )
        if cur.rowcount != 1:
            raise ValueError("foreign, stale or terminal update")

    def due(self, now):
        return list(
            self.db.execute(
                """SELECT id,state FROM intents WHERE
             state='uncertain' OR (state IN ('NEW','PARTIALLY_FILLED') AND expiry<=?)""",
                (now,),
            )
        )

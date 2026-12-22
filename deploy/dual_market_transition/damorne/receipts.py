"""Durable, one-way SOXL receipt reconciliation. No submission or cancellation."""

import json
from decimal import Decimal as D

from .recovery import (
    reconcile_usdm_limit_order,
    reconcile_usdm_limit_fills,
    UsdMLimitFill,
)


class Receipts:
    def __init__(self, journal, scope):
        if not scope:
            raise ValueError("missing ledger scope")
        self.journal = journal
        db = self.db = journal.db
        db.execute(
            "CREATE TABLE IF NOT EXISTS binding (slot INTEGER PRIMARY KEY CHECK(slot=1), namespace TEXT, scope TEXT)"
        )
        db.execute("INSERT OR IGNORE INTO binding VALUES(1,?,?)", (journal.namespace, scope))
        if db.execute("SELECT namespace,scope FROM binding").fetchall() != [
            (journal.namespace, scope)
        ]:
            raise ValueError("ledger scope changed")
        db.execute(
            "CREATE TABLE IF NOT EXISTS broker (client TEXT PRIMARY KEY, oid INTEGER UNIQUE, status TEXT NOT NULL)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS executions (tid INTEGER PRIMARY KEY, client TEXT NOT NULL, payload TEXT NOT NULL)"
        )
        db.execute("CREATE TABLE IF NOT EXISTS pending_read (client TEXT PRIMARY KEY)")
        db.execute("""CREATE TRIGGER IF NOT EXISTS block_unknown BEFORE INSERT ON intents
            WHEN EXISTS (SELECT 1 FROM pending_read)
            BEGIN SELECT RAISE(ABORT,'reconcile pending read first'); END""")
        self.scope = scope

    def _pending(self, key):
        # Persist before I/O so interruption or an inconsistent read blocks new intents.
        self._intent(key)
        self.db.execute("INSERT OR IGNORE INTO pending_read VALUES(?)", (key,))

    def unresolved(self):
        return sorted(x[0] for x in self.db.execute("SELECT client FROM pending_read"))

    def _intent(self, key):
        row = self.db.execute(
            "SELECT decision,state,observed FROM intents WHERE id=?", (key,)
        ).fetchone()
        if not row:
            raise ValueError("unknown client id")
        q = json.loads(row[0])
        if (
            q["newClientOrderId"] != key
            or q["symbol"] != "SOXLUSDT"
            or q["timeInForce"] not in ("GTX", "GTC")
        ):
            raise ValueError("unsupported intent")
        return q, row[1], row[2]

    def fills(self, key):
        d = {}
        for tid, s in self.db.execute("SELECT tid,payload FROM executions WHERE client=?", (key,)):
            a = json.loads(s)
            d[tid] = UsdMLimitFill(
                a["symbol"],
                a["orderId"],
                a["id"],
                a["time"],
                D(a["qty"]),
                D(a["price"]),
                D(a["commission"]),
                a["commissionAsset"],
                D(a["realizedPnl"]),
                a["maker"],
            )
        return d

    def apply(self, key, order, trades, now):
        self._pending(key)
        db = self.db
        db.execute("BEGIN IMMEDIATE")
        try:
            q, old, seen = self._intent(key)
            if type(now) != int or now < seen:
                raise ValueError("stale receipt")
            prior = db.execute("SELECT oid,status FROM broker WHERE client=?", (key,)).fetchone()
            known = prior[0] if prior else None
            durable = self.fills(key)
            qty = sum((r.quantity for r in durable.values()), D(0))
            r = reconcile_usdm_limit_order(q, qty, order, known_order_id=known)
            if r.status == "UNKNOWN":
                raise ValueError("order still unknown")
            added = reconcile_usdm_limit_fills(q, r, durable, trades)
            for f in added:
                if f.commission_asset != "USDT" or (q["timeInForce"] == "GTX" and not f.maker):
                    raise ValueError("unexpected fee asset or liquidity")
                limit = D(q["price"])
                if f.price > limit if q["side"] == "BUY" else f.price < limit:
                    raise ValueError("fill outside limit")
                payload = dict(
                    id=f.trade_id,
                    symbol=f.symbol,
                    orderId=f.broker_order_id,
                    time=f.timestamp_ms,
                    qty=str(f.quantity),
                    price=str(f.price),
                    commission=str(f.commission),
                    commissionAsset=f.commission_asset,
                    realizedPnl=str(f.realized_pnl),
                    maker=f.maker,
                )
                db.execute(
                    "INSERT INTO executions VALUES(?,?,?)", (f.trade_id, key, json.dumps(payload))
                )
                qty += f.quantity
            final = reconcile_usdm_limit_order(q, qty, order, known_order_id=known)
            status = "EXPIRED" if final.status == "EXPIRED_IN_MATCH" else final.status
            if old in ("FILLED", "CANCELED", "REJECTED", "EXPIRED"):
                if added or not prior or prior[1] != final.status or old != status:
                    raise ValueError("terminal receipt changed")
            else:
                self.journal.observe(key, status, now)
                db.execute(
                    "INSERT INTO broker VALUES(?,?,?) ON CONFLICT(client) DO UPDATE SET status=excluded.status",
                    (key, final.broker_order_id, final.status),
                )
            db.execute("DELETE FROM pending_read WHERE client=?", (key,))
            db.commit()
            return final, added
        except Exception:
            db.rollback()
            raise

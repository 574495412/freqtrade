"""SOXLB long-only order projection. No margin, transfers, or netting against pre-existing balances."""

import hashlib, json, sqlite3
from decimal import Decimal as D, ROUND_CEILING, ROUND_DOWN
from .executor import Binance, SPOT_RESERVED, millis

PAIR = "SOXLBUSDT"
ORDER = "/api/v3/order"
TRADES = "/api/v3/myTrades"


class Spot(Binance):
    host = "https://api.binance.com"

    def request(self, method, route, params, *, deadline=None):
        if (method, route) == ("GET", "/api/v3/account") and params == {"omitZeroBalances": "true"}:
            return self._guarded(method, route, params, None)
        if params.get("symbol") != PAIR or (method, route) not in {
            ("GET", ORDER),
            ("GET", TRADES),
            ("GET", "/api/v3/openOrders"),
            ("POST", ORDER),
            ("DELETE", ORDER),
        }:
            raise ValueError("spot scope")
        if method != "GET":
            if not self.writes:
                raise PermissionError("read only")
            if method == "DELETE":
                if set(params) != {"symbol", "origClientOrderId"} or not params[
                    "origClientOrderId"
                ].startswith("dmb-"):
                    raise ValueError("foreign cancel")
            elif (
                params.get("type") not in ("LIMIT", "LIMIT_MAKER")
                or not params.get("newClientOrderId", "").startswith("dmb-")
                or params.get("side") not in ("BUY", "SELL")
            ):
                raise ValueError("unsupported spot order")
        return self._guarded(method, route, params, deadline)


class SpotExecutor:
    def __init__(self, venue, path, clock=millis):
        self.venue = venue
        self.clock = clock
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS identity(slot INTEGER PRIMARY KEY CHECK(slot=1),scope TEXT)"
        )
        self.db.execute("INSERT OR IGNORE INTO identity VALUES(1,?)", (venue.scope,))
        if self.db.execute("SELECT scope FROM identity").fetchone() != (venue.scope,):
            raise ValueError("wrong account")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS spot(id TEXT PRIMARY KEY, intent TEXT, expiry INTEGER, terminal INTEGER, oid INTEGER UNIQUE, fills TEXT)"
        )
        self.db.commit()

    def balances(self):
        owned = spent = D(0)
        for raw, history in self.db.execute("SELECT intent,fills FROM spot"):
            sign = 1 if json.loads(raw)["side"] == "BUY" else -1
            for f in json.loads(history):
                owned += sign * D(f["qty"])
                spent += sign * D(f["quoteQty"])
                if f["commissionAsset"] == "SOXLB":
                    owned -= D(f["commission"])
                else:
                    spent += D(f["commission"])
        return owned, spent

    def submit(
        self, e, *, bid, ask, free_cash, free_base, available_budget, observed_ms, cutover, feed_ok
    ):
        now = self.clock()
        if (
            e["symbol"] != "SOXL-USDT"
            or e["position_side"] != "LONG"
            or e["event_type"] != "tape_order_submitted"
            or e["side"] not in ("buy", "sell")
            or e.get("execution", "passive") not in ("passive", "aggressive")
            or not e["active_after_ms"] <= now < e["expire_at_ms"]
            or not 0 <= now - observed_ms < 1000
        ):
            raise ValueError("invalid long signal or stale book")
        buy = e["side"] == "buy"
        px, q = D(str(e["limit_price"])), D(str(e["quantity"]))
        bid, ask = D(str(bid)), D(str(ask))
        if not (
            0 < bid <= ask
            and 0 < q <= 922327
            and 0 < px <= 100000
            and q % D(".001") == px % D(".01") == 0
            and (not buy or px * q >= 5)
        ):
            raise ValueError("spot filters")
        passive = e.get("execution", "passive") == "passive"
        if passive and (px >= ask if buy else px <= bid):
            raise ValueError("would take liquidity")
        if not passive and (px < ask if buy else px > bid):
            raise ValueError("outside native limit")
        key = (
            "dmb-"
            + hashlib.sha256(f"{e['tape_order_id']}/{e['active_after_ms']}".encode()).hexdigest()[
                :28
            ]
        )
        params = dict(
            symbol=PAIR,
            side=e["side"].upper(),
            type="LIMIT_MAKER" if passive else "LIMIT",
            price=format(px, "f"),
            quantity=format(q, "f"),
            newClientOrderId=key,
        )
        if not passive:
            params["timeInForce"] = "GTC"
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("SELECT 1 FROM spot WHERE terminal=0").fetchone():
                raise ValueError("working or unknown")
            owned, spent = self.balances()
            if buy:
                need = px * q * D("1.0015")
                if (
                    cutover is not True
                    or feed_ok is not True
                    or need
                    > min(
                        D(str(free_cash)),
                        D(str(available_budget)),
                        SPOT_RESERVED - max(D(0), spent),
                        SPOT_RESERVED - owned * ask,
                    )
                ):
                    raise ValueError("spot cash exhausted or disabled")
            else:
                # Round a close down after base-asset fees. Never source other holdings.
                if owned <= 0 or q - owned >= D(".001"):
                    raise ValueError("foreign inventory")
                q = min(q, owned.quantize(D(".001"), rounding=ROUND_DOWN))
                if q <= 0 or q > D(str(free_base)):
                    raise ValueError("unavailable inventory")
                if q * px < 5:
                    # Improve a crossing sell limit only when the current bid covers it.
                    floor = (D(5) / q).quantize(D(".01"), rounding=ROUND_CEILING)
                    if passive or floor > bid or floor > 100000:
                        raise ValueError("below executable minimum")
                    px = floor
                params.update(quantity=format(q, "f"), price=format(px, "f"))
            self.db.execute(
                "INSERT INTO spot VALUES(?,?,?,0,NULL,'[]')",
                (key, json.dumps(params), e["expire_at_ms"]),
            )
        self.venue.request(
            "POST", ORDER, params, deadline=min(e["expire_at_ms"], observed_ms + 1000)
        )
        return self.refresh(key)

    def refresh(self, key):
        row = self.db.execute(
            "SELECT intent,oid,fills FROM spot WHERE id=? AND terminal=0", (key,)
        ).fetchone()
        if not row:
            raise ValueError("not owned or terminal")
        p = json.loads(row[0])
        query = dict(symbol=PAIR, origClientOrderId=key)
        a = self.venue.request("GET", ORDER, query)
        oid = a["orderId"]
        if (
            a["clientOrderId"] != key
            or type(oid) != int
            or oid <= 0
            or row[1] not in (None, oid)
            or any(a[k] != p[k] for k in ("symbol", "side", "type"))
            or D(a["origQty"]) != D(p["quantity"])
            or D(a["price"]) != D(p["price"])
        ):
            raise ValueError("receipt mismatch")
        fills = self.venue.request("GET", TRADES, dict(symbol=PAIR, orderId=oid, limit=1000))
        if a != self.venue.request("GET", ORDER, query):
            raise ValueError("order changing")
        done = a["status"] in ("FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED")
        if not done and a["status"] not in ("NEW", "PARTIALLY_FILLED"):
            raise ValueError("unknown order")
        buy = p["side"] == "BUY"
        for f in fills:
            if (
                f["symbol"] != PAIR
                or f["orderId"] != oid
                or f["isBuyer"] is not buy
                or f["commissionAsset"] not in ("USDT", "SOXLB")
                or not (
                    D(f["qty"]) > 0
                    and D(f["quoteQty"]) > 0
                    and D(f["commission"]) >= 0
                    and D(f["price"]) > 0
                )
                or (D(f["price"]) > D(p["price"]) if buy else D(f["price"]) < D(p["price"]))
                or (p["type"] == "LIMIT_MAKER" and f["isMaker"] is not True)
            ):
                raise ValueError("invalid spot trade")
        qty = sum((D(f["qty"]) for f in fills), D(0))
        if (
            len({f["id"] for f in fills}) != len(fills)
            or any(f not in fills for f in json.loads(row[2]))
            or qty != D(a["executedQty"])
            or qty > D(p["quantity"])
            or (qty == D(p["quantity"])) != (a["status"] == "FILLED")
            or sum((D(f["quoteQty"]) for f in fills), D(0)) != D(a["cummulativeQuoteQty"])
        ):
            raise ValueError("missing fills")
        with self.db:
            update = self.db.execute(
                "UPDATE spot SET terminal=?,oid=?,fills=? WHERE id=? AND terminal=0 AND fills=?",
                (done, oid, json.dumps(fills), key, row[2]),
            )
            if not update.rowcount:
                raise ValueError("stale order")
        return done

    def cancel(self, key):
        if self.refresh(key):
            return True
        self.venue.request("DELETE", ORDER, dict(symbol=PAIR, origClientOrderId=key))
        return self.refresh(key)

    def recover(self):
        for key, expiry in self.db.execute(
            "SELECT id,expiry FROM spot WHERE terminal=0"
        ).fetchall():
            if self.clock() >= expiry:
                self.cancel(key)
            else:
                self.refresh(key)

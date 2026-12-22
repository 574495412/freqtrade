"""SOXL one-way execution. A caller supplies a current native decision and reconciled account."""

import hashlib
import hmac
import json
import time
from dataclasses import replace
from decimal import Decimal as D
from urllib.parse import urlencode

from .receipts import Receipts
from .journal import Journal

SYMBOL = "SOXLUSDT"
ORDER = "/fapi/v1/order"
TRADES = "/fapi/v1/userTrades"
HOST = "https://fapi.binance.com"
BUDGET = D("200")
SPOT_RESERVED = D("100")
BUFFER = D("1")
FUTURES_CAP = BUDGET - SPOT_RESERVED - BUFFER


def millis():
    return time.time_ns() // 1000000


def request_weight(method, route, params):
    """USD-M signed reads only. Retain the existing conservative write/spot budget."""
    if method == "GET":
        if route == ORDER and params.get("symbol") == SYMBOL:
            return 1
        if route == "/api/v3/openOrders":
            return 6 if params.get("symbol") == "SOXLBUSDT" else 80
        if route == "/fapi/v1/income":
            return 30
        if route in {"/fapi/v1/openOrders", "/fapi/v1/openAlgoOrders"}:
            return 1 if params.get("symbol") == SYMBOL else 40
        if route in {
            TRADES,
            "/fapi/v3/positionRisk",
            "/fapi/v1/symbolConfig",
            "/fapi/v1/accountConfig",
            "/fapi/v3/balance",
            "/fapi/v3/account",
        }:
            return 5
    return 20


class Binance:
    """Dedicated session with the Freqtrade shared request budget. No global cancel, wallet transfer or settings endpoints."""

    host = HOST

    def __init__(self, session, credentials, *, guard, writes=False):
        if guard is None:
            raise ValueError("missing shared budget")
        self.guard = guard
        self.session = session
        self.key = credentials["key"]
        self.secret = credentials["secret"]
        if not self.key or not self.secret:
            raise ValueError("missing account")
        self.scope = "mainnet:" + hashlib.sha256(self.key.encode()).hexdigest()
        self.writes = writes is True

    def request(self, method, route, params, *, deadline=None):
        if params.get("symbol") != SYMBOL or (method, route) not in {
            ("GET", ORDER),
            ("GET", TRADES),
            ("GET", "/fapi/v1/income"),
            ("POST", ORDER),
            ("DELETE", ORDER),
            ("GET", "/fapi/v1/symbolConfig"),
            ("GET", "/fapi/v1/openOrders"),
            ("GET", "/fapi/v1/openAlgoOrders"),
            ("GET", "/fapi/v3/positionRisk"),
        }:
            raise ValueError("unsupported request")
        if method != "GET":
            if not self.writes:
                raise PermissionError("read only")
            if method == "POST":
                if (
                    params.get("type") != "LIMIT"
                    or params.get("positionSide") != "BOTH"
                    or params.get("timeInForce") not in ("GTX", "GTC")
                    or not params.get("newClientOrderId", "").startswith("dm686-")
                ):
                    raise ValueError("unowned submission")
            elif set(params) != {"symbol", "origClientOrderId"} or not params[
                "origClientOrderId"
            ].startswith("dm686-"):
                raise ValueError("unowned cancellation")
        return self._guarded(method, route, params, deadline)

    def _guarded(self, method, route, params, deadline, *, timed_read=False):
        if timed_read and method != "GET":
            raise ValueError("only reads may be timed")
        ticket = self.guard.acquire(
            request_weight(method, route, params),
            max_wait=10
            if method == "GET"
            else (4 if route in ("/fapi/v1/marginType", "/fapi/v1/leverage") else 1),
        )
        try:
            self.guard.before_transport()
            if method == "POST" and (deadline is None or millis() >= deadline):
                raise ValueError("expired after quota wait")
            sent = time.monotonic()
            result = self._send(method, route, params)
            return (sent, result) if timed_read else result
        finally:
            self.guard.release(ticket)

    def _send(self, method, route, params):
        query = urlencode(dict(params, timestamp=millis(), recvWindow=3000))
        sig = hmac.new(self.secret.encode(), query.encode(), hashlib.sha256).hexdigest()
        try:
            r = self.session.request(
                method,
                self.host + route + "?" + query + "&signature=" + sig,
                headers={"X-MBX-APIKEY": self.key},
                allow_redirects=False,
                timeout=4,
            )
            self.guard.response(r.status_code, r.headers, r.text)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        raise RuntimeError("unverified venue response")


class Executor:
    def __init__(self, venue, path, clock=millis, *, slot=None):
        self.slot = slot
        self.venue = venue
        self.clock = clock
        self.journal = Journal(path, "damorne-soxl")
        self.book = Receipts(self.journal, venue.scope)

    def position(self):
        total = D(0)
        for key, raw in self.book.db.execute("SELECT id,decision FROM intents"):
            sign = 1 if json.loads(raw)["side"] == "BUY" else -1
            total += sign * sum((f.quantity for f in self.book.fills(key).values()), D(0))
        return total

    def submit(self, event, snapshot, *, leo_free, remaining_budget):
        # These are observed ceilings, never a request to move Leo collateral.
        now = self.clock()
        if not 0 <= now - snapshot.account_time_ms <= 1000 or snapshot.position != self.position():
            raise ValueError("stale account or foreign SOXL")
        if any(getattr(snapshot, k) is not True for k in ("one_way", "reconciled")):
            raise ValueError("unverified account")
        if any(
            not D(str(x)).is_finite()
            for x in (leo_free, remaining_budget, snapshot.available, snapshot.equity)
        ):
            raise ValueError("invalid allocation")
        x = replace(
            snapshot,
            account_time_ms=now,
            available=min(D(str(snapshot.available)), D(str(leo_free)), D(str(remaining_budget))),
            equity=min(D(str(snapshot.equity)), FUTURES_CAP),
            fee_rate=max(D("0.0008"), D(str(snapshot.fee_rate))),
            feed_ok=snapshot.feed_ok is True,
            isolated=snapshot.isolated is True,
            nfi_cutover_confirmed=snapshot.nfi_cutover_confirmed is True,
        )

        def reserve(q):
            if (
                event.get("entry_leverage") != x.leverage
                or type(event.get("entry_leverage")) != int
            ):
                raise ValueError("incorrect native leverage")
            if self.slot is None:
                raise ValueError("missing shared margin slot")
            self.slot.acquire(q, x, remaining_budget)

        order = self.journal.stage(event, x, now, reserve=reserve)
        q = order.params
        key = q["newClientOrderId"]
        # A lost response leaves a committed uncertain row. Never resend.
        if self.clock() >= order.cancel_ms:
            raise ValueError("expired during dispatch")
        self.venue.request(
            "POST", ORDER, q, deadline=min(order.cancel_ms, snapshot.account_time_ms + 1000)
        )
        return self.refresh(key)

    def refresh(self, key):
        self.book._pending(key)
        query = dict(symbol=SYMBOL, origClientOrderId=key)
        first = self.venue.request("GET", ORDER, query)
        if first["clientOrderId"] != key or first["symbol"] != SYMBOL:
            raise ValueError("foreign receipt")
        trades = self.venue.request(
            "GET", TRADES, dict(symbol=SYMBOL, orderId=first["orderId"], limit=1000)
        )
        last = self.venue.request("GET", ORDER, query)
        if first != last:
            raise ValueError("inflight fill")
        return self.book.apply(key, last, trades, self.clock())

    def cancel(self, key):
        result, added = self.refresh(key)
        if result.can_release_order:
            return result, added
        self.book._pending(key)
        self.venue.request("DELETE", ORDER, dict(symbol=SYMBOL, origClientOrderId=key))
        final, more = self.refresh(key)
        return final, added + more

    def recover(self):
        rows = self.book.db.execute(
            "SELECT id,expiry FROM intents WHERE state IN ('uncertain','NEW','PARTIALLY_FILLED')"
        ).fetchall()
        for key, expiry in rows:
            if self.clock() >= expiry:
                self.cancel(key)
            else:
                self.refresh(key)

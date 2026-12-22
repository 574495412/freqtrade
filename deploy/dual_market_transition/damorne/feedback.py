"""Signed production observations. Never infer ownership from an instrument or a prefix."""

from contextlib import contextmanager
from decimal import Decimal as D
from pathlib import Path
import sys, json
import time

from ..inspect_both import report
from .executor import Binance, SYMBOL, TRADES, millis
from .settings import Settings, identity
from .spot import Spot, PAIR, TRADES as SPOT_TRADES


def scoped(rows, symbol):
    if not isinstance(rows, list) or any(r["symbol"] != symbol for r in rows):
        raise ValueError("wrong symbol")
    return rows


def read_fills(client, since):
    """Read a bounded overlap. Reject truncated history instead of moving the cursor."""
    spot = isinstance(client, Spot)
    symbol, path = (PAIR, SPOT_TRADES) if spot else (SYMBOL, TRADES)
    if type(since) is not int or not 0 < millis() - since <= 86400000:
        raise ValueError("invalid lookback")
    rows = scoped(
        client.request("GET", path, dict(symbol=symbol, startTime=since, limit=1000)), symbol
    )
    if len(rows) >= 1000:
        raise ValueError("truncated")
    fills = {}
    for row in rows:
        if (
            row["time"] < since
            or row["time"] > millis()
            or type(row["id"]) is not int
            or row["id"] in fills
        ):
            raise ValueError("inconsistent receipt")
        for k in ("price", "qty", "commission"):
            n = D(row[k])
            if not n.is_finite() or (k != "commission" and n <= 0):
                raise ValueError("invalid economics")
        if not row["commissionAsset"] or type(row["orderId"]) is not int:
            raise ValueError("no order linkage")
        fills[row["id"]] = row
    return fills


def compare_fills(rows, actual, since, spot):
    saved = {}
    for r in rows:
        if r["time"] < since:
            continue
        if r["id"] in saved:
            raise ValueError("duplicate ledger fill")
        saved[r["id"]] = r
    if saved.keys() != actual.keys():
        raise ValueError("missing or unowned trade")
    for tid, r in saved.items():
        seen = actual[tid]
        exact = ["time", "symbol", "orderId", "commissionAsset"] + (
            ["isBuyer", "isMaker"] if spot else ["maker"]
        )
        decimal = ["qty", "price", "commission"] + (["quoteQty"] if spot else ["realizedPnl"])
        if any(r[k] != seen[k] for k in exact) or any(D(r[k]) != D(seen[k]) for k in decimal):
            raise ValueError("changed fill")


def refresh_owned(executor, since):
    """Refresh journaled orders, then match the overlapping trade window in both directions."""
    spot = isinstance(executor.venue, Spot)
    if spot:
        db = executor.db
        keys = [k for (k,) in db.execute("SELECT id FROM spot WHERE terminal=0")]
    else:
        db = executor.book.db
        keys = set(executor.book.unresolved())
        keys.update(
            x[0]
            for x in db.execute(
                "SELECT id FROM intents WHERE state IN ('NEW','PARTIALLY_FILLED','uncertain')"
            )
        )
    for key in sorted(keys):
        executor.refresh(key)
    fills = read_fills(executor.venue, since)
    if spot:
        rows = [r for (raw,) in db.execute("SELECT fills FROM spot") for r in json.loads(raw)]
    else:
        if executor.book.unresolved():
            raise ValueError("pending receipt")
        rows = [json.loads(raw) for (raw,) in db.execute("SELECT payload FROM executions")]
    compare_fills(rows, fills, since, spot)
    return executor.balances() if spot else executor.position()


@contextmanager
def connect(market):
    import requests
    from deploy.runtime_recovery_20261111 import preflight as owner
    from freqtrade.request_guard_http import configured_guard

    if market not in ("spot", "futures"):
        raise ValueError("market")
    base = owner.STATE / market
    path = base / "credentials.json"
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise PermissionError()
    with requests.Session() as s:
        s.trust_env = False
        s.proxies.update(owner.account_proxies(owner.read(base / "config.json")))
        args = (s, owner.read(path)["exchange"])
        guard = configured_guard()
        if market == "spot":
            yield Spot(*args, guard=guard), None
        else:
            yield Binance(*args, guard=guard), Settings(*args, guard=guard)


def observe(market):
    before = report(market)
    spot = market == "spot"
    symbol = PAIR if spot else SYMBOL
    prefix = "/api/v3/" if spot else "/fapi/v1/"
    with connect(market) as (client, settings):
        if client.writes:
            raise PermissionError()
        fills = read_fills(client, millis() - 3600000)
        working = scoped(client.request("GET", prefix + "openOrders", dict(symbol=symbol)), symbol)
        if spot:
            account = client.request("GET", "/api/v3/account", {"omitZeroBalances": "true"})
            if account["canTrade"] is not True:
                raise ValueError("disabled")
            flat = all(
                D(b["free"]) == D(b["locked"]) == 0
                for b in account["balances"]
                if b["asset"] == "SOXLB"
            )
        else:
            scope, _ = identity(before["pid"])
            if settings.config()[0] != "ISOLATED":
                raise ValueError("mode")
            flat = all(
                D(r["positionAmt"]) == 0
                for r in scoped(
                    client.request("GET", "/fapi/v3/positionRisk", dict(symbol=symbol)), symbol
                )
            )
            working += scoped(
                client.request("GET", prefix + "openAlgoOrders", dict(symbol=symbol)), symbol
            )
            start = time.monotonic()
            free = settings.check_wallet(scope)
            print(
                "verified wallet",
                free.is_finite() and free >= 0,
                "fresh within 1s",
                time.monotonic() - start < 1,
            )
        if report(market) != before:
            raise ValueError("worker changed")
        print(
            market,
            "flat",
            flat,
            "working",
            len(working),
            "fills last hour",
            len(fills),
            "NFI",
            before["open_trades"],
            "open orders",
            before["open_orders"],
            "GET only",
            flush=True,
        )


if __name__ == "__main__":
    if Path.cwd() != Path("/opt/freqtrade"):
        raise SystemExit(2)
    import traceback

    failed = False
    for market in ("spot", "futures"):
        try:
            observe(market)
        except Exception as e:
            frame = traceback.extract_tb(e.__traceback__)[-1]
            print(market, type(e).__name__, Path(frame.filename).name, frame.lineno)
            failed = True
    sys.exit(int(failed))

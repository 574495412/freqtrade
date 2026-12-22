"""Observe current positions and open orders, with no credentials or quantities in output."""

from pathlib import Path
import hashlib, hmac, sys
from decimal import Decimal
from urllib.parse import urlencode
from contextlib import closing
import sqlite3

if __package__:
    from .inspect_both import report, MARKETS
else:
    from inspect_both import report, MARKETS


def compare(market, rows, account):
    expected = {}
    for pair, amount, short in rows:
        key = pair.split(":")[0].replace("/", "") if market == "futures" else pair.split("/")[0]
        expected[key] = expected.get(key, Decimal(0)) + Decimal(str(amount)) * (-1 if short else 1)
    if market == "spot":
        actual = {
            x["asset"]: Decimal(x["free"]) + Decimal(x["locked"])
            for x in account["balances"]
            if x["asset"] != "USDT"
        }
    else:
        actual = {}
        for x in account["positions"]:
            qty = Decimal(x["positionAmt"])
            if qty:
                if x["symbol"] in actual:
                    raise ValueError("hedged")
                actual[x["symbol"]] = qty
    actual = {k: q for k, q in actual.items() if q}
    return dict(
        ledger=len(rows),
        venue=len(actual),
        extra=len(actual.keys() - expected.keys()),
        absent=len(expected.keys() - actual.keys()),
        size_diff=sum(expected[k] != actual[k] for k in actual.keys() & expected.keys()),
    )


def run(k, owner):
    before = report(k)
    root = owner.STATE / k
    path = root / "credentials.json"
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise PermissionError()
    cred = owner.read(path)["exchange"]
    future = k == "futures"
    host = "https://fapi.binance.com" if future else "https://api.binance.com"
    prefix = "/fapi/v1/" if future else "/api/v3/"
    with owner.GuardedSession(max_wait=10) as s:
        s.trust_env = False
        s.proxies.update(owner.account_proxies(owner.read(root / "config.json")))

        def get(route):
            clock = s.get(host + prefix + "time", timeout=5, allow_redirects=False)
            if clock.status_code != 200:
                raise RuntimeError()
            params = dict(timestamp=clock.json()["serverTime"], recvWindow=10000)
            params["signature"] = hmac.new(
                cred["secret"].encode(), urlencode(params).encode(), hashlib.sha256
            ).hexdigest()
            response = s.get(
                host + route,
                params=params,
                headers={"X-MBX-APIKEY": cred["key"]},
                timeout=6,
                allow_redirects=False,
            )
            if response.status_code != 200:
                print(k, route, response.status_code)
                raise RuntimeError()
            return response.json()

        account = get("/fapi/v3/account" if future else "/api/v3/account")
        orders = get(prefix + "openOrders")
        algo = get(prefix + "openAlgoOrders") if future else []
        if not isinstance(orders, list) or not isinstance(algo, list):
            raise ValueError()
        mode = get(prefix + "accountConfig") if future else {}
    with closing(sqlite3.connect((root / "trades.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("select pair,amount,is_short from trades where is_open=1").fetchall()
        ids = {str(t[0]) for t in db.execute("select order_id from orders where ft_is_open=1")}
    if future:
        from ownership import observe

        try:
            print("Leo matches", observe(before["pid"], account, orders))
        except Exception as err:
            print("Leo unverified", type(err).__name__)
        print(
            "HYPE only",
            all(
                x["symbol"] == "HYPEUSDT"
                for x in orders + account["positions"]
                if "positionAmt" not in x or Decimal(x["positionAmt"])
            ),
        )
    else:
        uni = sum(
            Decimal(x["free"]) + Decimal(x["locked"])
            for x in account["balances"]
            if x["asset"] == "UNI"
        )
        own = sum(Decimal(str(r[1])) for r in rows if r[0] == "UNI/USDT")
        print("UNI relative to ledger", "below" if uni < own else "above" if uni > own else "equal")
    remote = {str(x["orderId"]) for x in orders}
    print(
        k,
        compare(k, rows, account),
        dict(
            open_orders=len(remote),
            diff=len(ids ^ remote),
            algo=len(algo),
            dual=mode.get("dualSidePosition"),
            stable=report(k) == before,
        ),
    )


if __name__ == "__main__":
    if Path.cwd() != Path("/opt/freqtrade"):
        raise SystemExit(2)
    sys.path.insert(0, str(Path.cwd()))
    from deploy.runtime_recovery_20261111 import preflight

    for k in MARKETS:
        try:
            run(k, preflight)
        except Exception as exc:
            import traceback

            t = traceback.extract_tb(exc.__traceback__)[-1]
            print(k, "unverified", type(exc).__name__, Path(t.filename).name, t.lineno)
    print("HOLD")

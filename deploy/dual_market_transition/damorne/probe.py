"""Read the running Freqtrade account contract without changing settings."""

import sys
from pathlib import Path


def main():
    if Path.cwd() != Path("/opt/freqtrade"):
        raise ValueError("wrong runtime")
    sys.path.insert(0, str(Path.cwd()))
    from deploy.runtime_recovery_20261111 import preflight as owner
    from freqtrade.request_guard_http import configured_guard
    import requests

    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from dual_market_transition.damorne.executor import Binance, SYMBOL
    from dual_market_transition.inspect_both import report

    from dual_market_transition.damorne.spot import Spot, PAIR

    if "spot" in sys.argv[1:]:
        before = report("spot")
        base = owner.STATE / "spot"
        path = base / "credentials.json"
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise PermissionError()
        with requests.Session() as session:
            session.trust_env = False
            session.proxies.update(owner.account_proxies(owner.read(base / "config.json")))
            client = Spot(session, owner.read(path)["exchange"], guard=configured_guard())
            account = client.request("GET", "/api/v3/account", {"omitZeroBalances": "true"})
            from decimal import Decimal

            owned = any(
                b["asset"] == "SOXLB" and (Decimal(b["free"]) + Decimal(b["locked"])) > 0
                for b in account["balances"]
            )
            print("SOXLB existing", owned, "spot canTrade", account["canTrade"], flush=True)
            orders = client.request("GET", "/api/v3/openOrders", dict(symbol=PAIR))
            if not isinstance(orders, list) or any(r["symbol"] != PAIR for r in orders):
                raise ValueError("scope")
            print(
                "SOXLB working",
                len(orders),
                "worker inventory stable",
                before == report("spot"),
                "writes",
                client.writes,
            )
        return
    before = report("futures")
    base = owner.STATE / "futures"
    path = base / "credentials.json"
    if path.is_symlink() or path.stat().st_mode & 0o077:
        raise PermissionError()
    with requests.Session() as session:
        session.trust_env = False
        session.proxies.update(owner.account_proxies(owner.read(base / "config.json")))
        client = Binance(session, owner.read(path)["exchange"], guard=configured_guard())

        def read(route):
            rows = client.request("GET", route, dict(symbol=SYMBOL))
            if not isinstance(rows, list) or any(r["symbol"] != SYMBOL for r in rows):
                raise ValueError("scope")
            return rows

        (cfg,) = read("/fapi/v1/symbolConfig")
        print(
            "SOXL",
            cfg["marginType"],
            cfg["leverage"],
            "autoAdd",
            cfg["isAutoAddMargin"],
            flush=True,
        )
        print(
            "SOXL risk rows",
            len(read("/fapi/v3/positionRisk")),
            "regular",
            len(read("/fapi/v1/openOrders")),
            "conditional",
            len(read("/fapi/v1/openAlgoOrders")),
        )
        print("unchanged worker inventory", before == report("futures"), "writes", client.writes)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        import traceback

        frame = traceback.extract_tb(exc.__traceback__)[-1]
        print(type(exc).__name__, Path(frame.filename).name, frame.lineno)
        sys.exit(2)

"""Run from the active checkout with its own quota guard. No order or balance values exported."""

from pathlib import Path
import json, os, sys, tempfile

if __package__:
    from .inspect_both import report, MARKETS
else:
    from inspect_both import report, MARKETS


def check(market, observe):
    before = report(market)
    with tempfile.TemporaryDirectory() as tmp:
        info = observe(market, Path(tmp))
    after = report(market)
    if (
        before != after
        or info["methods"] != ["GET"]
        or info["orders_submitted"]
        or info["orders_cancelled"]
    ):
        raise ValueError("unstable or unexpected observation")
    return dict(
        ledger=info["native_open_trade_count"],
        orders=info["exchange_open_order_count"],
        extra_spot_orders=info.get("unowned_spot_orders_preserved"),
        positions_match=True,
    )


if __name__ == "__main__":
    root = Path("/opt/freqtrade")
    if Path.cwd() != root:
        raise SystemExit("wrong runtime")
    sys.path.insert(0, str(root))
    from deploy.runtime_recovery_20261111.preflight import observe

    os.umask(0o077)
    print(
        "demo pair in process", all(os.getenv("DAMORNE_DEMO_API_" + s) for s in ("KEY", "SECRET"))
    )
    for k in MARKETS:
        try:
            print(k, check(k, observe))
        except Exception as exc:
            print(k, "unverified", type(exc).__name__)
    print("HOLD: conditional orders, residual inventory and external owners need separate checks")

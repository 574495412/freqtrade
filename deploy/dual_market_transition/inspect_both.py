"""Read-only inventory for the ECS spot and futures workers. Never enables trading."""

import json, sqlite3, subprocess
from pathlib import Path
from contextlib import closing

ROOT = Path("/opt/freqtrade/user_data/deployment")
MARKETS = ("spot", "futures")


def snapshot(db):
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        return dict(
            open_trades=conn.execute(
                "SELECT strategy,pair,is_short,count(*) FROM trades WHERE is_open GROUP BY strategy,pair,is_short"
            ).fetchall(),
            open_orders=conn.execute("SELECT count(*) FROM orders WHERE ft_is_open").fetchone()[0],
        )


def pid(market):
    if market not in MARKETS:
        raise ValueError(market)
    UNIT = f"freqtrade-live-{market}.service"
    return int(
        subprocess.check_output(
            ["systemctl", "show", UNIT, "--property=MainPID", "--value"], timeout=5
        )
    )


def report(market):
    DB = ROOT / "mainnet-100-20261109" / market / "trades.sqlite"
    worker = pid(market)
    if worker <= 0:
        raise RuntimeError("inactive")
    proc = Path("/proc") / str(worker)
    args = (proc / "cmdline").read_bytes().split(b"\0")
    if b"--worker" not in args or args[args.index(b"--worker") + 1] != market.encode():
        raise RuntimeError("unrecognized worker")
    if not any(
        f.stat().st_ino == DB.stat().st_ino and f.stat().st_dev == DB.stat().st_dev
        for f in (proc / "fd").iterdir()
        if f.exists()
    ):
        raise RuntimeError("ledger not linked to worker")
    keys = [
        item.partition(b"=")[0].lower() for item in (proc / "environ").read_bytes().split(b"\0")
    ]
    info = snapshot(DB)
    if pid(market) != worker:
        raise RuntimeError("worker changed")
    return dict(
        pid=worker,
        leo_env_present=any(b"leo_worker" in k for k in keys),
        venue_reconciled=False,
        **info,
    )


def inventory():
    result = {}
    for market in MARKETS:
        try:
            result[market] = report(market)
        except Exception as exc:
            result[market] = dict(error=type(exc).__name__, venue_reconciled=False)
    return dict(release="HOLD", markets=result)


if __name__ == "__main__":
    data = inventory()
    print(json.dumps(data))
    if any("error" in r for r in data["markets"].values()):
        raise SystemExit(2)

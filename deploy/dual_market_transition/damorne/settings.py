"""SOXL-only account settings. No trading or transfer routes."""

from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
import hashlib
import sqlite3

from .executor import Binance, SYMBOL, millis


def identity(pid, *, require_clear=True):
    # Read only the configured shared ledger and its identity from the actual running worker.
    prefix = b"FREQTRADE__EXCHANGE__SHARED_USDM_MARGIN__"
    env = (Path("/proc") / str(pid) / "environ").read_bytes().split(b"\0")

    def field(name):
        head = prefix + name.encode() + b"="
        (value,) = [item[len(head) :] for item in env if item.startswith(head)]
        return value.decode()

    path = Path(field("LEDGER")).resolve(strict=True)
    if not path.is_relative_to("/opt/freqtrade/user_data/deployment") or not path.is_file():
        raise ValueError("ledger outside runtime")
    scope = field("ACCOUNT_SCOPE")
    from .executor import FUTURES_CAP

    if D(field("LEO_WORKER__RESERVE_FOR_INCUMBENT_USDT")) != FUTURES_CAP:
        raise ValueError("incumbent allocation mismatch")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        if db.execute("SELECT account_scope,environment FROM wallet_identity").fetchall() != [
            (scope, "mainnet")
        ]:
            raise ValueError("worker scope differs from wallet")
        pending = db.execute(
            "SELECT count(*) FROM margin_reservations WHERE released=0 AND symbol=?", (SYMBOL,)
        ).fetchone()[0]
        if pending and require_clear:
            raise ValueError("SOXL reservation pending")
    return scope, path


class Settings(Binance):
    def request(self, *args, **kwargs):
        raise PermissionError("no trading routes")

    def check_wallet(self, scope):
        cfg = self._guarded("GET", "/fapi/v1/accountConfig", {}, None)
        if (
            cfg.get("dualSidePosition") is not False
            or cfg.get("multiAssetsMargin") is not False
            or cfg.get("canTrade") is not True
        ):
            raise ValueError("not a one way USDT wallet")
        balances = self._guarded("GET", "/fapi/v3/balance", {}, None)
        (wallet,) = [b for b in balances if b["asset"] == "USDT"]
        alias = wallet["accountAlias"]
        if (
            not alias
            or hashlib.sha256(f"binance:usdm:USDT:mainnet:{alias}".encode()).hexdigest() != scope
        ):
            raise ValueError("wrong account")
        return D(wallet["availableBalance"])

    def config(self):
        (cfg,) = self._guarded("GET", "/fapi/v1/symbolConfig", dict(symbol=SYMBOL), None)
        if (
            cfg["symbol"] != SYMBOL
            or cfg["marginType"] not in {"ISOLATED", "CROSSED"}
            or str(cfg["isAutoAddMargin"]).lower() != "false"
        ):
            raise ValueError("unexpected SOXL settings")
        return cfg["marginType"], int(cfg["leverage"])

    def prepare(self, scope, check_worker, *, isolate=False, leverage=None):
        if leverage is not None and (type(leverage) != int or not 1 <= leverage <= 25):
            raise ValueError("invalid native leverage")
        self.check_wallet(scope)
        mode, lev = self.config()
        if leverage is not None and mode != "ISOLATED":
            raise ValueError("isolate first")
        for route in ("/fapi/v1/openAlgoOrders", "/fapi/v1/openOrders", "/fapi/v3/positionRisk"):
            if self._guarded("GET", route, dict(symbol=SYMBOL), None) != []:
                raise ValueError("SOXL is not flat and clear")
        if check_worker() is not True:
            raise ValueError("worker changed")
        if isolate and mode != "ISOLATED":
            if not self.writes:
                raise PermissionError("settings read only")
            out = self._guarded(
                "POST",
                "/fapi/v1/marginType",
                dict(symbol=SYMBOL, marginType="ISOLATED"),
                millis() + 5000,
            )
            if out.get("code") != 200:
                raise ValueError("missing acknowledgement")
            mode = "ISOLATED"
        elif leverage is not None and leverage != lev:
            if not self.writes:
                raise PermissionError("settings read only")
            out = self._guarded(
                "POST", "/fapi/v1/leverage", dict(symbol=SYMBOL, leverage=leverage), millis() + 5000
            )
            if out.get("symbol") != SYMBOL or out.get("leverage") != leverage:
                raise ValueError("missing leverage acknowledgement")
            lev = leverage
        if self.config() != (mode, lev):
            raise ValueError("configuration not confirmed")
        return mode, lev


def main(apply):
    import requests
    from ..inspect_both import report
    from deploy.runtime_recovery_20261111 import preflight as owner
    from freqtrade.request_guard_http import configured_guard

    if Path.cwd() != Path("/opt/freqtrade"):
        raise ValueError("invalid runtime")
    before = report("futures")
    if not before["leo_env_present"]:
        raise ValueError("Leo not linked")
    scope, path = identity(before["pid"])
    print("Leo shared wallet matched, SOXL pending claims 0", flush=True)
    base = owner.STATE / "futures"
    key = base / "credentials.json"
    if key.is_symlink() or key.stat().st_mode & 0o077:
        raise PermissionError()

    def stable():
        return report("futures") == before and identity(before["pid"]) == (scope, path)

    with requests.Session() as session:
        session.trust_env = False
        session.proxies.update(owner.account_proxies(owner.read(base / "config.json")))
        client = Settings(
            session, owner.read(key)["exchange"], guard=configured_guard(), writes=apply
        )
        print(
            "SOXL verified",
            client.prepare(scope, stable, isolate=apply),
            "same worker",
            stable(),
            flush=True,
        )


if __name__ == "__main__":
    import sys, traceback

    try:
        if sys.argv[1:] not in ([], ["--isolate-flat-soxl"]):
            raise ValueError("unexpected arguments")
        main(len(sys.argv) > 1)
    except Exception as exc:
        f = traceback.extract_tb(exc.__traceback__)[-1]
        print(type(exc).__name__, Path(f.filename).name, f.lineno)
        sys.exit(2)

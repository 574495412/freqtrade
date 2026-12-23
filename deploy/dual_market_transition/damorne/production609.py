"""Scoped production wiring. The command line performs read-only preflight only."""

import os
from contextlib import contextmanager
from decimal import Decimal as D
from pathlib import Path
import fcntl
import threading
from ..inspect_both import pid as unit_pid, ROOT, snapshot
from .binding import Binding, protected_floor
from .bridge609 import AccountClock
from .cycle609 import Cycle
from .executor import Executor, FUTURES_CAP, SYMBOL, millis
from .feedback import connect, report, scoped
from .journal import Snapshot
from .margin import amount, SharedSlot
from .quota609 import public
from .route609 import Route
from .spot import SpotExecutor, PAIR
from .state609 import native_state
from .stream609 import KEY


def paused(market, pid):
    proc = Path("/proc") / str(pid)
    env = (proc / "environ").read_bytes().split(b"\0")
    if b"FREQTRADE__INITIAL_STATE=paused" not in env:
        return False
    if market == "futures":
        if b"LEO_HOST_ONLY=1" not in env:
            return False
        paths = [
            fd.readlink().name
            for fd in (proc / "fd").iterdir()
            if fd.exists() and "FLOCK" in (proc / "fdinfo" / fd.name).read_text()
        ]
        if not any(
            name.endswith(".leo-worker") and name[:-11] + ".hype-route" in paths for name in paths
        ):
            return False
    path = (
        Path("/opt/freqtrade/user_data/deployment/mainnet-100-20261109") / market / "freqtrade.log"
    )
    with path.open("rb") as log:
        log.seek(max(0, path.stat().st_size - 262144))
        lines = [line for line in log if b"Changing state" in line or b"Bot heartbeat" in line]
    return bool(lines and b"PAUSED" in lines[-1])


def retired(pids):
    if unit_pid("spot") != 0:
        return False
    legacy = snapshot(ROOT / "mainnet-100-20261109/spot/trades.sqlite")
    if legacy["open_orders"] or any(row[1] != "UNI/USDT" for row in legacy["open_trades"]):
        return False
    data = report("futures")
    return (
        data["pid"] == pids["futures"]
        and not data["open_orders"]
        and not data["open_trades"]
        and paused("futures", data["pid"])
        and unit_pid("spot") == 0
    )


def quote(url, symbol, guard):
    import requests

    weight = {
        ("https://api.binance.com/api/v3/ticker/bookTicker", PAIR): 2,
        ("https://fapi.binance.com/fapi/v1/premiumIndex", SYMBOL): 1,
    }[(url, symbol)]
    with public.slot(urgent=True):
        ticket = guard.acquire(weight, max_wait=2)
        try:
            guard.before_transport()
            sent = millis()
            r = requests.get(url, params={"symbol": symbol}, timeout=2, allow_redirects=False)
            guard.response(r.status_code, r.headers, r.text)
            if r.status_code != 200:
                raise ValueError("quote rejected")
            return sent, r.json()
        finally:
            guard.release(ticket)


def spot_book():
    from freqtrade.request_guard_http import configured_guard

    sent, b = quote("https://api.binance.com/api/v3/ticker/bookTicker", PAIR, configured_guard())
    bid, ask = amount(b["bidPrice"]), amount(b["askPrice"])
    if b["symbol"] != PAIR or not 0 < bid <= ask or not 0 <= millis() - sent < 1000:
        raise ValueError("stale spot quote")
    return bid, ask, sent


class Funding:
    def __init__(self, ex):
        self.ex = ex
        self.db = ex.book.db
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS funding(id INTEGER PRIMARY KEY,t INTEGER,receipt TEXT)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS funding_origin(id INTEGER PRIMARY KEY CHECK(id=1), t INTEGER NOT NULL)"
        )
        self.db.execute("""CREATE TRIGGER IF NOT EXISTS record_origin AFTER INSERT ON intents
            BEGIN INSERT OR IGNORE INTO funding_origin VALUES(1, NEW.observed); END""")
        self.db.execute(
            "INSERT OR IGNORE INTO funding_origin SELECT 1,min(observed) FROM intents HAVING count(*)>0"
        )
        self.checked = None

    def __call__(self):
        import json

        now = millis()
        if self.checked is None or now // 60000 != self.checked // 60000:
            first = self.db.execute("SELECT min(t) FROM funding_origin").fetchone()[0]
            if first is not None:
                start = max(first, (self.checked or first) - 3600000)
                if now - start >= 7 * 86400000:
                    raise ValueError("funding history gap")
                rows = self.ex.venue.request(
                    "GET",
                    "/fapi/v1/income",
                    dict(
                        symbol=SYMBOL,
                        incomeType="FUNDING_FEE",
                        startTime=start,
                        endTime=now,
                        limit=1000,
                    ),
                )
                if len(rows) >= 1000:
                    raise ValueError("funding truncated")
                seen = set()
                for row in scoped(rows, SYMBOL):
                    tid = row["tranId"]
                    if (
                        row["incomeType"] != "FUNDING_FEE"
                        or row["asset"] != "USDT"
                        or not D(row["income"]).is_finite()
                        or type(tid) != int
                        or tid in seen
                        or not start <= row["time"] <= now
                    ):
                        raise ValueError("invalid funding")
                    seen.add(tid)
                    raw = json.dumps(row, sort_keys=True)
                    self.db.execute(
                        "INSERT OR IGNORE INTO funding VALUES(?,?,?)", (tid, row["time"], raw)
                    )
                    if self.db.execute(
                        "SELECT receipt FROM funding WHERE id=?", (tid,)
                    ).fetchone() != (raw,):
                        raise ValueError("funding changed")
                if seen != {
                    i
                    for (i,) in self.db.execute(
                        "SELECT id FROM funding WHERE t BETWEEN ? AND ?", (start, now)
                    )
                }:
                    raise ValueError("missing funding")
            self.checked = now
        return sum(
            (
                D(json.loads(raw)["income"])
                for (raw,) in self.db.execute("SELECT receipt FROM funding")
            ),
            D(0),
        )


def observe(account, funding, cutover):
    ex = account.futures
    b = account.binding
    mode, lev = b.settings.config()

    def read(path):
        return scoped(ex.venue.request("GET", path, dict(symbol=SYMBOL)), SYMBOL)

    if mode != "ISOLATED" or read("/fapi/v1/openAlgoOrders"):
        raise ValueError("unexpected account risk")
    orders = read("/fapi/v1/openOrders")
    risk = read("/fapi/v3/positionRisk")
    if risk:
        (item,) = risk
        used = amount(item["positionInitialMargin"])
        mark = amount(item["markPrice"])
    else:
        used = D(0)
        sent, item = quote("https://fapi.binance.com/fapi/v1/premiumIndex", SYMBOL, ex.venue.guard)
        if not 0 <= millis() - sent < 1000:
            raise ValueError("delayed mark response")
        if item["symbol"] != SYMBOL or not 0 <= millis() - item["time"] < 3000:
            raise ValueError("stale mark")
        mark = amount(item["markPrice"])
    net = funding()
    free = b.available()
    at = millis()
    state, events = native_state(ex, risk, orders, mark, free, net, account.cursor)
    if events or not b.stable():
        raise ValueError("account changed before dispatch")
    reserved = D(0)
    for o in orders:
        if o["reduceOnly"] is not True:
            raise ValueError("pending entry")
        reserved += amount(D(o["origQty"]) - D(o["executedQty"]))
    room = amount(state["available_cash"])
    cap = min(FUTURES_CAP, amount(state["equity"]))
    ids = frozenset(o["clientOrderId"] for o in orders)
    x = Snapshot(
        SYMBOL,
        ex.position(),
        reserved,
        used,
        D(0),
        room,
        cap,
        mark,
        lev,
        True,
        True,
        True,
        True,
        cutover(),
        at,
        D(".0008"),
        ids,
    )
    return x, max(D(0), free - ex.slot.leo_floor()), room


@contextmanager
def session(folder, stop, *, authorized=False):
    if type(authorized) != bool or not __debug__:
        raise PermissionError()
    folder = Path(folder)
    if folder.is_symlink() or folder.stat().st_mode & 0o077 or folder.stat().st_uid != os.getuid():
        raise PermissionError("private state required")
    pids = {"futures": report("futures")["pid"]}

    def cutover():
        return not stop.is_set() and retired(pids)

    with (
        (folder / "owner.lock").open("a") as lock,
        connect("spot") as (sv, _),
        connect("futures") as (fv, settings),
    ):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not cutover():
            raise ValueError("NFI or Leo state")
        binding = Binding(pids["futures"], settings)
        future = Executor(fv, folder / "futures.sqlite")
        spot = SpotExecutor(sv, folder / "spot.sqlite")
        db = future.book.db
        try:
            free = binding.available()
            db.execute(
                "CREATE TABLE IF NOT EXISTS protection(id INTEGER PRIMARY KEY CHECK(id=1),scope TEXT,floor TEXT)"
            )
            row = db.execute("SELECT scope,floor FROM protection WHERE id=1").fetchone()
            if row is None:
                if free <= FUTURES_CAP:
                    raise ValueError("no separate Leo allocation")
                floor = protected_floor(free, free - FUTURES_CAP)
                if authorized:
                    db.execute("INSERT INTO protection VALUES(1,?,?)", (binding.scope, str(floor)))
            else:
                if row[0] != binding.scope or not amount(row[1]):
                    raise ValueError("invalid protected scope")
                floor = amount(row[1])
            account = AccountClock(future, binding, spot, millis() - 3600000)
            funding = Funding(future)
            if not authorized:
                state, events, cash = account.snapshot(1, funding())
                if (
                    events
                    or state["positions"][KEY]
                    or state["pending_orders"][KEY]
                    or cash["free_base"]
                    or cash["working"]
                    or cash["free_cash"] <= 0
                    or free <= floor
                    or not cutover()
                ):
                    raise ValueError("initial account not clear")
                from types import SimpleNamespace

                future.slot = SimpleNamespace(leo_floor=lambda: floor)
                started = millis()
                x, available, room = observe(account, funding, cutover)
                checked = millis()
                spot_book()
                if (
                    x.position
                    or x.open_ids
                    or not x.nfi_cutover_confirmed
                    or min(available, room) <= 0
                    or fv.writes
                    or sv.writes
                    or settings.writes
                ):
                    raise ValueError("read-only dispatch rehearsal")
                print("OBSERVE_MS", checked - started, "BOOK_MS", millis() - checked, flush=True)
                yield None
                return
            future.slot = SharedSlot.from_worker(
                binding.pid, binding.available, lambda: floor, cutover
            )
            route = Route(
                future, settings, binding.scope, cutover, lambda: observe(account, funding, cutover)
            )
            worker = Cycle(account, route, spot_book, cutover, funding, stop)
            sv.writes = fv.writes = settings.writes = True
            try:
                worker.initialize(1)
                yield worker
            finally:
                sv.writes = fv.writes = settings.writes = False
        finally:
            db.close()
            spot.db.close()


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as folder, session(folder, threading.Event()):
        print("SIGNED_PREFLIGHT_ONLY no orders or settings changes")

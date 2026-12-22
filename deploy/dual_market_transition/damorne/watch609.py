"""Read-only worker for continuous Binance feed and order-intent auditing."""

import json
import os
import signal
import sqlite3
import sys
import threading
from pathlib import Path
from .observer import run
from .bridge609 import instructions
from .stream609 import KEY
from .executor import FUTURES_CAP, millis


class Audit:
    def __init__(self, db, seed):
        self.db = db
        self.seed = seed
        self.latest = -1
        self.count = 0
        db.execute(
            "CREATE TABLE IF NOT EXISTS clocks(t INTEGER PRIMARY KEY,observed INTEGER,events TEXT)"
        )
        row = db.execute("SELECT max(t) FROM clocks").fetchone()
        if row[0] is not None:
            self.latest = row[0]

    def __call__(self, stream, tick, mark):
        if tick <= self.latest or not 0 <= millis() - tick < 5000:
            raise ValueError("invalid or duplicate clock")
        state = dict(self.seed, previous_mark_closes={KEY: float(mark)})
        changes = stream.decide(tick, state)
        plans = instructions(stream, state, changes)
        at = millis()
        payload = json.dumps(plans, allow_nan=False, default=str)
        with self.db:
            self.db.execute("INSERT INTO clocks VALUES(?,?,?)", (tick, at, payload))
            if not self.count % 360:
                self.db.execute("DELETE FROM clocks WHERE t<?", (tick - 7 * 86400000,))
        self.latest = tick
        self.count += 1
        print("AUDIT_ONLY", tick, at - tick, len(plans), flush=True)


def seed():
    return dict(
        positions={},
        pending_orders={},
        pending_reductions={},
        equity=float(FUTURES_CAP),
        available_cash=float(FUTURES_CAP),
    )


def main(folder):
    import fcntl

    os.umask(0o077)
    folder = Path(folder)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_mode & 0o077 or folder.stat().st_uid != os.getuid():
        raise PermissionError("private state required")
    lock = os.open(folder / "worker.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    db = sqlite3.connect(folder / "signals.sqlite")
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    try:
        failures = 0
        while not stop.is_set():
            session = threading.Event()

            def halt():
                while not session.wait(0.2):
                    if stop.is_set():
                        session.set()
                        return

            watcher = threading.Thread(target=halt, daemon=True)
            watcher.start()
            audit = Audit(db, seed())
            try:
                print("START_AUDIT_ONLY", millis(), flush=True)
                run(None, consumer=audit, stop=session)
            except Exception as e:
                import traceback

                frame = traceback.extract_tb(e.__traceback__)[-1]
                print(
                    "FEED_OFFLINE",
                    type(e).__name__,
                    Path(frame.filename).name,
                    frame.lineno,
                    flush=True,
                )
            finally:
                session.set()
                watcher.join()
            if stop.is_set():
                return
            failures = 1 if audit.count >= 12 else min(failures + 1, 5)
            stop.wait(min(900, 30 * 2**failures))
    finally:
        db.close()
        os.close(lock)


if __name__ == "__main__":
    main(sys.argv[1])

"""Synchronous account owner with an independent feed thread and bounded event mailbox."""

import threading
from queue import Queue, Empty
from .executor import millis
from .cycle609 import ExpiredInput, FlatReadCooldown
from .observer import run
from .production609 import session
from .supervise609 import deadlines


class FeedLost(RuntimeError):
    pass


def serve(worker, stop, feed=run, *, parent=None):
    # Consumer owns the native stream until acknowledgement, even during shutdown.
    mailbox = Queue(maxsize=1)
    failures = []
    baseline = worker.last

    def publish(stream, tick, mark):
        ack = threading.Event()
        mailbox.put_nowait((stream, tick, mark, ack))
        while not ack.wait(0.1):
            if stop.is_set():
                return

    def renew_flat_cadence():
        until = worker.flat_cadence_until()
        publish.flat_until_ms = until if type(until) is int else 0

    publish.flat_until_ms = 0
    def produce():
        try:
            feed(None, consumer=publish, stop=stop)
        except BaseException as e:
            failures.append(e)
        finally:
            stop.set()

    reader = threading.Thread(target=produce, name="binance-public", daemon=True)
    reader.start()
    try:
        while not stop.is_set():
            if parent is not None and parent.is_set():
                break
            times = [t for t in deadlines(worker.future, worker.spot) if t is not None]
            now = millis()
            if times and min(times) <= now:
                publish.flat_until_ms = 0
                worker.recover()
                renew_flat_cadence()
                continue
            wait = min(0.25, (min(times) - now) / 1000) if times else 0.25
            try:
                stream, tick, mark, ack = mailbox.get(timeout=wait)
            except Empty:
                if not stop.is_set() and not any(t is not None for t in times):
                    try:
                        previous_idle = worker.idle
                        worker.refresh_flat(baseline)
                        if worker.idle is not previous_idle:
                            renew_flat_cadence()
                    except FlatReadCooldown as exc:
                        failures.append(exc)
                        stop.set()
                continue
            try:
                if not stop.is_set():
                    publish.flat_until_ms = 0
                    worker(stream, tick, mark)
                    renew_flat_cadence()
                    print("RECONCILED_CLOCK", tick, millis() - tick, flush=True)
            except ExpiredInput as exc:
                # Only the pre-decision age gate raises this. Never retry an
                # interrupted decision or an unknown exchange response.
                if worker.failed:
                    raise
                print("EXPIRED_INPUT_MS", tick, exc.args[0], flush=True)
                failures.append(exc)
                stop.set()
            finally:
                ack.set()
    finally:
        stop.set()
        try:
            if parent is not None and not parent.is_set() and failures:
                worker.shutdown(reconnecting=True)
            else:
                worker.shutdown()
        finally:
            reader.join(timeout=10)
        if reader.is_alive():
            raise RuntimeError("feed shutdown not confirmed")
    if failures:
        raise FeedLost("feed stopped") from failures[0]


def run_account(folder, stop, *, authorized=False):
    if authorized is not True:
        raise PermissionError("no order authorization")
    failures = 0
    while not stop.is_set():
        current = threading.Event()
        with session(folder, current, authorized=True) as worker:
            baseline = worker.last
            try:
                serve(worker, current, parent=stop)
                return
            except FeedLost as exc:
                failures = 1 if worker.last > baseline else min(5, failures + 1)
                print("RECONNECT", failures, type(exc.__cause__).__name__, flush=True)
                # Keep the account lock and service expiry during reconnect backoff.
                import time

                delay = min(120, 5 * 2**failures)
                quota = isinstance(exc.__cause__, FlatReadCooldown)
                if quota:
                    # Follow the actual persisted cooldown rather than warming up
                    # the feed and making more reads during an exchange hold.
                    delay = max(
                        delay,
                        worker.future.venue.guard.cooldown_delay(),
                        worker.spot.venue.guard.cooldown_delay(),
                    )
                    print("FLAT_QUOTA_WAIT", round(delay, 1), flush=True)
                end = time.monotonic() + delay
                while not stop.is_set():
                    remaining = end - time.monotonic()
                    if remaining <= 0:
                        # Another consumer may have extended the shared cooldown.
                        if quota:
                            remaining = max(
                                worker.future.venue.guard.cooldown_delay(),
                                worker.spot.venue.guard.cooldown_delay(),
                            )
                            if remaining > 0:
                                end = time.monotonic() + remaining
                                continue
                        break
                    due = [t for t in deadlines(worker.future, worker.spot) if t is not None]
                    if due and min(due) <= millis():
                        worker.recover()
                    else:
                        stop.wait(min(30 if quota and not due else 0.25, remaining))


def main(args):
    import os
    import signal
    from pathlib import Path
    from .executor import BUDGET, SPOT_RESERVED, FUTURES_CAP, BUFFER

    if args != ["--live-200"] or (BUDGET, SPOT_RESERVED, FUTURES_CAP, BUFFER) != (200, 100, 99, 1):
        raise PermissionError("live scope not selected")
    folder = Path("/var/lib/damorne609")
    if Path.cwd() != Path("/opt/freqtrade") or os.environ.get("STATE_DIRECTORY") != str(folder):
        raise PermissionError("wrong runtime")
    stop = threading.Event()

    def halt(*_):
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, halt)
    run_account(folder, stop, authorized=True)


if __name__ == "__main__":
    import sys

    main(sys.argv[1:])

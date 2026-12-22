"""Synchronous account owner with an independent feed thread and bounded event mailbox."""

import threading
from queue import Queue, Empty
from .executor import millis
from .observer import run
from .production609 import session
from .supervise609 import deadlines


def serve(worker, stop, feed=run):
    # Consumer owns the native stream until acknowledgement, even during shutdown.
    mailbox = Queue(maxsize=1)
    failures = []

    def publish(stream, tick, mark):
        ack = threading.Event()
        mailbox.put_nowait((stream, tick, mark, ack))
        while not ack.wait(0.1):
            if stop.is_set():
                return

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
            times = [t for t in deadlines(worker.future, worker.spot) if t is not None]
            now = millis()
            if times and min(times) <= now:
                worker.recover()
                continue
            wait = min(0.25, (min(times) - now) / 1000) if times else 0.25
            try:
                stream, tick, mark, ack = mailbox.get(timeout=wait)
            except Empty:
                continue
            try:
                if not stop.is_set():
                    worker(stream, tick, mark)
                    print("RECONCILED_CLOCK", tick, millis() - tick, flush=True)
            finally:
                ack.set()
    finally:
        stop.set()
        try:
            worker.shutdown()
        finally:
            reader.join(timeout=10)
        if reader.is_alive():
            raise RuntimeError("feed shutdown not confirmed")
    if failures:
        raise RuntimeError("feed stopped") from failures[0]


def run_account(folder, stop, *, authorized=False):
    if authorized is not True:
        raise PermissionError("no order authorization")
    with session(folder, stop, authorized=True) as worker:
        serve(worker, stop)

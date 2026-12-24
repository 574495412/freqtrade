"""Reconcile account state and translate native callbacks. No transport writes."""

from .stream609 import KEY
from .state609 import account_state, spot_state
from .executor import millis


def instructions(stream, state, changes):
    if not changes:
        return ()
    if set(changes) != {KEY} or len(changes[KEY]) != 1:
        raise ValueError("ambiguous one-way change")
    ((side, order),) = changes[KEY].items()
    if side not in ("LONG", "SHORT"):
        raise ValueError("unexpected side")
    if any(
        k != side
        for name in ("positions", "pending_orders", "pending_reductions")
        for k in state[name].get(KEY, {})
    ):
        raise ValueError("opposite exposure")
    if order is None or any(
        state[name].get(KEY) for name in ("pending_orders", "pending_reductions")
    ):
        raise ValueError("cancel and reconcile before replacement")
    if "primary" in order:
        if side != "SHORT":
            raise ValueError("unexpected group")
        return stream.split_exit(order, state, stream.last)
    return (stream.instruction(side, order, state, f"{stream.last}/{side}"),)


class AccountClock:
    def __init__(self, futures, binding, spot, since):
        self.futures, self.binding, self.spot, self.since = futures, binding, spot, since
        self.cursor = None
        self.failed = False
        self.empty_spot = None

    def cash_snapshot(self, *, force=False, max_age_ms=60000):
        # An empty unchanged spot journal cannot create a futures fill.
        # A real spot dispatch always requests an independent fresh spot_state.
        # The longer TTL is only used by verified-flat maintenance; callers
        # must force a fresh spot snapshot before dispatching a cached decision.
        at = millis()
        if (
            not force
            and self.empty_spot is not None
            and 0 <= at - self.empty_spot[0] < max_age_ms
            and self.spot.db.total_changes == self.empty_spot[1]
        ):
            cash = dict(self.empty_spot[2])
        else:
            # Do not retain a cache following a failed/blocked real refresh.
            self.empty_spot = None
            cash = spot_state(self.spot, self.since)
            if not cash["working"] and not cash["free_base"]:
                self.empty_spot = (at, self.spot.db.total_changes, dict(cash))
        return cash

    def snapshot(self, mark, funding, *, force_spot=False, spot_max_age_ms=60000):
        cash = self.cash_snapshot(force=force_spot, max_age_ms=spot_max_age_ms)
        state, events = account_state(
            self.futures, self.binding, mark, self.since, self.cursor, funding
        )
        return state, events, cash

    def advance(self, stream, tick, snapshot):
        if self.failed:
            raise ValueError("reconciliation required")
        self.failed = True
        state, events, cash = snapshot
        if events:
            ids = [x[0] for x in events]
            if (
                ids != sorted(set(ids))
                or self.cursor is not None
                and ids[0] <= self.cursor
                or any(at > tick for _, at, _ in events)
                or len({at for _, at, _ in events}) != 1
            ):
                raise ValueError("replay distinct fill clocks separately")
        changes = stream.decide(tick, state, [f for _, _, f in events])
        plans = instructions(stream, state, changes)
        if events:
            self.cursor = events[-1][0]
        self.failed = False
        return plans


def signed_observation(n):
    from .feedback import connect, report
    from .binding import Binding
    from .executor import Executor
    from .spot import SpotExecutor
    from .observer import run

    if not 0 <= n <= 10:
        raise ValueError("duration")
    with connect("spot") as (spot, _), connect("futures") as (future, settings):
        if spot.writes or future.writes or settings.writes:
            raise PermissionError()
        binding = Binding(report("futures")["pid"], settings)
        clock = AccountClock(
            Executor(future, ":memory:"),
            binding,
            SpotExecutor(spot, ":memory:"),
            millis() - 3600000,
        )

        def check():
            # Disposable journals accept only a flat initial state. Replace mark at every tick.
            state, events, cash = clock.snapshot(1, 0)
            if (
                events
                or cash["working"]
                or cash["free_base"]
                or cash["free_cash"] <= 0
                or state["available_cash"] <= 0
                or any(state["positions"].values())
                or any(state["pending_orders"].values())
            ):
                raise ValueError("not clear")
            return state

        initial = check()
        print("SIGNED_FLAT_START", flush=True)
        if n == 0:
            return
        try:
            run(n, initial)
        finally:
            check()
            print("SIGNED_FLAT_END", flush=True)


if __name__ == "__main__":
    import sys

    signed_observation(int(sys.argv[1]))

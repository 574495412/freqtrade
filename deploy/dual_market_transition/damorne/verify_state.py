"""Validate the first flat handover with fresh GETs and disposable, empty journals."""

import sys
from .feedback import connect, report
from .binding import Binding
from .state609 import account_state, spot_state
from .executor import Executor, millis, SYMBOL
from .spot import SpotExecutor
from .market609 import get


def verify(market):
    with connect(market) as (venue, settings):
        if venue.writes:
            raise PermissionError()
        since = millis() - 3600000
        if market == "spot":
            ex = SpotExecutor(venue, ":memory:")
            state = spot_state(ex, since)
            if state["working"] or state["free_base"] or state["free_cash"] <= 0:
                raise ValueError("spot not clear")
        else:
            b = Binding(report("futures")["pid"], settings)
            ex = Executor(venue, ":memory:")
            r = get(
                "https://fapi.binance.com/fapi/v1/markPriceKlines",
                params=dict(symbol=SYMBOL, interval="1m", limit=2),
                timeout=5,
            )
            r.raise_for_status()
            last, current = r.json()
            if not last[6] + 1 == current[0] or not current[0] <= millis() <= current[6]:
                raise ValueError("stale mark")
            state, events = account_state(ex, b, last[4], since, None, 0)
            if (
                events
                or any(state["positions"].values())
                or any(state["pending_orders"].values())
                or state["available_cash"] <= 0
            ):
                raise ValueError("futures not clear")
        print(market, "initial state validated, no assigned funds")


if __name__ == "__main__":
    (market,) = sys.argv[1:]
    if market not in ("spot", "futures"):
        raise ValueError("scope")
    verify(market)

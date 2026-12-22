"""Use the existing Leo wallet observer with the released incumbent margin slot."""

from time import monotonic
from .settings import identity
from .margin import SharedSlot, amount
from .executor import SYMBOL, FUTURES_CAP
from ..inspect_both import report


def fresh(mode_at, balance_at, now):
    return mode_at <= balance_at <= now and now - balance_at < 1 and now - mode_at < 5


class Binding:
    def __init__(self, pid, settings):
        self.pid = pid
        self.settings = settings
        self.scope, self.path = identity(pid, require_clear=False)

    def stable(self):
        return report("futures")["pid"] == self.pid and identity(self.pid, require_clear=False) == (
            self.scope,
            self.path,
        )

    def available(self):
        # Only a completed, verified but stale GET pair can be sampled again.
        # Never repeat an order, failed transport or uncertain response.
        for attempt in range(2):
            value = self.sample()
            if value is not None:
                return value
        raise ValueError("stale wallet")

    def sample(self):
        from src.trading.connectors.binance.usdm_margin_reservations import verified_available_usdt

        mode_at, cfg = self.settings._guarded(
            "GET", "/fapi/v1/accountConfig", {}, None, timed_read=True
        )
        start, balances = self.settings._guarded(
            "GET", "/fapi/v3/balance", {}, None, timed_read=True
        )
        value = verified_available_usdt(cfg, balances, self.scope, "mainnet")
        if not fresh(mode_at, start, monotonic()):
            return None
        return value

    def visible(self, position, at):
        from src.trading.connectors.binance.usdm_margin_reservations import wallet_covers_usdm_fills

        if not self.stable():
            return False
        account = self.settings._guarded("GET", "/fapi/v3/account", {}, None)
        return (
            wallet_covers_usdm_fills(account, SYMBOL, position, at, self.available())
            and self.stable()
        )

    def bind(self, cutover, protected):
        # Freeze the external allocation at handover. Never lower it on a falling free balance.
        if not self.stable() or cutover() is not True:
            raise ValueError("not retired")
        floor = protected_floor(self.available(), protected)
        return SharedSlot.from_worker(self.pid, self.available, lambda: floor, cutover)


def protected_floor(free, protected):
    minimum = amount(protected)
    if minimum <= 0:
        raise ValueError("no Leo floor")
    return max(minimum, amount(free) - FUTURES_CAP)


if __name__ == "__main__":
    from .feedback import connect
    from src.trading.connectors.binance.usdm_margin_reservations import wallet_covers_usdm_fills

    with connect("futures") as (_, settings):
        binding = Binding(report("futures")["pid"], settings)
        if not binding.stable():
            raise ValueError("wrong worker")
        print(
            "verified shared available", binding.available() >= 0, "same worker", binding.stable()
        )

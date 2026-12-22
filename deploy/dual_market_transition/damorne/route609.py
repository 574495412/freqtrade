"""Bind the original decision leverage to SOXL only. Never resize a delayed signal."""

from .executor import SYMBOL


class Route:
    def __init__(self, executor, settings, wallet_scope, stable, observe):
        if (
            executor.venue.scope != settings.scope
            or executor.slot is None
            or executor.slot.ledger.account_scope != wallet_scope
        ):
            raise ValueError("wallet mismatch")
        self.executor = executor
        self.settings = settings
        self.scope = wallet_scope
        self.stable = stable
        self.observe = observe

    def dispatch(self, event):
        if event.get("symbol") != "SOXL-USDT" or event.get("event_type") != "tape_order_submitted":
            raise ValueError("not SOXL")
        if not event["active_after_ms"] <= self.executor.clock() < event["expire_at_ms"]:
            raise ValueError("not active")
        entry = (event["position_side"], event["side"]) in (("LONG", "buy"), ("SHORT", "sell"))
        if entry:
            lev = event.get("entry_leverage")
            if (
                type(lev) != int
                or not 1 <= lev <= 25
                or not self.stable()
                or not self.executor.slot.cutover()
            ):
                raise ValueError("no cutover or leverage")
            mode, current = self.settings.config()
            if mode != "ISOLATED":
                raise ValueError("wrong margin mode")
            if current != lev:
                if self.executor.position() != 0:
                    raise ValueError("no in-position change")
                mode, current = self.settings.prepare(self.scope, self.stable, leverage=lev)
            if (mode, current) != ("ISOLATED", lev):
                raise ValueError("not applied")
        x, free, budget = self.observe()
        if x.symbol != SYMBOL or (
            entry and (not x.isolated or x.leverage != lev or not self.stable())
        ):
            raise ValueError("stale route")
        if self.executor.clock() >= event["expire_at_ms"]:
            raise ValueError("expired during account checks")
        return self.executor.submit(event, x, leo_free=free, remaining_budget=budget)

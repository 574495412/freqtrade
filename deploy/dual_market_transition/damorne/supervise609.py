"""Coordinate expiry and reservation recovery independently from the market feed."""

from .executor import SYMBOL, millis


def deadlines(futures, spot):
    left = futures.book.db.execute(
        "SELECT min(expiry) FROM intents WHERE state IN ('uncertain','NEW','PARTIALLY_FILLED')"
    ).fetchone()[0]
    right = spot.db.execute("SELECT min(expiry) FROM spot WHERE terminal=0").fetchone()[0]
    return left, right


def recover_both(futures, spot, binding, clock=millis):
    """One pass, including the other venue if one side failed. Never submit or replace."""
    if (
        futures.venue.scope != binding.settings.scope
        or not binding.stable()
        or futures.slot is None
        or futures.slot.ledger.account_scope != binding.scope
    ):
        raise ValueError("unverified recovery scope")
    due = deadlines(futures, spot)
    failures = []
    for _, worker in sorted(
        zip(due, (futures, spot)), key=lambda pair: float("inf") if pair[0] is None else pair[0]
    ):
        try:
            worker.recover()
        except Exception as e:
            failures.append(e)
    if failures:
        raise RuntimeError("order recovery incomplete") from failures[0]
    due = deadlines(futures, spot)
    if (
        any(t is not None and t <= clock() for t in due)
        or futures.book.unresolved()
        or futures.journal.due(clock())
        or not binding.stable()
    ):
        raise ValueError("expired or uncertain order")
    slot = futures.slot
    key = slot.ledger.pending_client_id("incumbent", SYMBOL)
    outstanding = [
        k
        for (k,) in futures.book.db.execute(
            "SELECT id FROM intents WHERE state IN ('NEW','PARTIALLY_FILLED')"
        )
        if futures.book._intent(k)[0]["reduceOnly"] == "false"
    ]
    if outstanding and outstanding != [key]:
        raise ValueError("unreserved opening order")
    if key is not None:
        q, state, _ = futures.book._intent(key)
        if q["reduceOnly"] != "false":
            raise ValueError("reservation on reduction")
        if state not in ("NEW", "PARTIALLY_FILLED"):
            slot.settle(key, futures, binding.visible)
    return min((t for t in due if t is not None), default=None)

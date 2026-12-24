"""One owner of the two journals, processing only causally observed account events."""

from decimal import Decimal as D, ROUND_DOWN
import pandas as pd
from freqtrade.request_guard_core import SharedCooldown
from .executor import SPOT_RESERVED, SYMBOL, millis
from .stream609 import KEY
from .bridge609 import instructions
from .supervise609 import recover_both
from .state609 import spot_state
from .margin import amount
from .route609 import BeforeSubmitExpiry
from .resume609 import capture, load, restore


def notify_fills(stream, tick, state, events, cursor):
    """Feed complete, ordered receipt batches before the clock. No future or duplicate events."""
    if not events:
        return cursor, {}
    ids = [row[0] for row in events]
    times = [row[1] for row in events]
    if (
        ids != sorted(set(ids))
        or cursor is not None
        and ids[0] <= cursor
        or times != sorted(times)
        or times[0] <= stream.last
        or times[-1] > tick
    ):
        raise ValueError("out of order receipt")
    # Rebuild the position at each exchange timestamp, not the eventual net position.
    final = state["positions"].get(KEY, {})
    signed = sum((1 if side == "LONG" else -1) * D(str(pos["size"])) for side, pos in final.items())
    signed -= sum(D(str(f["signed_quantity"])) for _, _, f in events)
    batch = []
    result = {}
    for i, (_, at, f) in enumerate(events):
        delta = D(str(f["signed_quantity"]))
        after = signed + delta
        if (
            signed * after < 0
            or (signed or after) * (1 if f["position_side"] == "LONG" else -1) <= 0
        ):
            raise ValueError("invalid side")
        signed = after
        batch.append(f)
        if i + 1 < len(events) and events[i + 1][1] == at:
            continue
        view = state
        if i + 1 < len(events):
            side = f["position_side"]
            pos = dict(final.get(side, {}), size=float(abs(signed)))
            view = dict(state, positions={KEY: {side: pos} if signed else {}})
        result = stream.engine.select_hedge_tape_orders(
            {}, view, pd.Timestamp(at, unit="ms"), batch
        )
        if result and i + 1 < len(events):
            raise ValueError("intermediate order needs reconciliation")
        batch = []
    return ids[-1], result


def spot_leg(event, held, owned, cash, ask):
    """Cash-backed LONG leg only, scaled down to available spot inventory and cash."""
    if event["position_side"] != "LONG":
        return None
    q = amount(event["quantity"])
    if event["side"] == "buy":
        px = max(amount(event["limit_price"]), amount(ask))
        q = min(q, amount(cash) / (px * D("1.0015")))
    elif event["side"] == "sell" and held > 0 and q <= held:
        q = owned * q / held
    else:
        raise ValueError("not an owned long")
    q = q.quantize(D(".001"), rounding=ROUND_DOWN)
    if q <= 0 or q * amount(event["limit_price"]) < 5:
        return None
    return dict(event, quantity=str(q), entry_leverage=None)


class ExpiredInput(ValueError):
    """No decision started. Rebuild the feed without replaying this tick."""


class FlatReadCooldown(RuntimeError):
    """Quota prevented a pre-decision read with no known owned exposure or pending order."""


FLAT_SPOT_CHECK_MS = 180000


class Cycle:
    def __init__(self, account, route, book, cutover, funding, stop, clock=millis):
        self.account = account
        self.future = account.futures
        self.spot = account.spot
        self.route = route
        self.book = book
        self.cutover = cutover
        self.funding = funding
        self.stop = stop
        self.clock = clock
        self.idle = None
        self.refresh_slot = None
        self.failed = True
        self.last = -1
        self.long_order = None
        self.db = self.future.book.db
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS decisions(t INTEGER PRIMARY KEY,status TEXT NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS checkpoints(id INTEGER PRIMARY KEY CHECK(id=1),cursor INTEGER,stamp INTEGER)"
        )

        self.db.execute(
            "CREATE TABLE IF NOT EXISTS native_checkpoint(id INTEGER PRIMARY KEY CHECK(id=1),payload TEXT NOT NULL,digest TEXT NOT NULL)"
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS skipped_entries(t INTEGER PRIMARY KEY,side TEXT,expiry INTEGER,observed INTEGER)"
        )
        self.saved = None
        self.exit_only = False

    def recover(self):
        return recover_both(self.future, self.spot, self.account.binding, self.clock)

    def initialize(self, mark):
        self.failed = True
        if (
            not self.cutover()
            or self.db.execute("SELECT 1 FROM decisions WHERE status!='complete'").fetchone()
        ):
            raise ValueError("unresolved decision or cutover")
        self.last = self.db.execute("SELECT coalesce(max(t),-1) FROM decisions").fetchone()[0]
        checkpoint = self.db.execute("SELECT cursor,stamp FROM checkpoints WHERE id=1").fetchone()
        native = self.db.execute(
            "SELECT payload,digest FROM native_checkpoint WHERE id=1"
        ).fetchone()
        if self.last >= 0:
            if not checkpoint or checkpoint[1] != self.last or not native:
                raise ValueError("missing native state")
            self.account.cursor = checkpoint[0]
            self.saved = load(native, self.last, self.account.cursor)
            self.long_order = self.saved[2]
        elif checkpoint or native:
            raise ValueError("orphan checkpoint")
        self.recover()
        if (
            self.saved
            and self.db.execute(
                "SELECT 1 FROM intents WHERE state IN ('NEW','PARTIALLY_FILLED')"
            ).fetchone()
        ):
            self.shutdown(reconnecting=True)
        state, events, cash = self.account.snapshot(mark, self.funding())
        sides = set(state["positions"].get(KEY, {}))
        active = bool(
            sides
            or any(state["pending_orders"].values())
            or cash["working"]
            or cash["free_base"]
            or events
        )
        if active:
            if (
                not self.saved
                or not sides <= self.saved[0].keys()
                or any(at <= self.last for _, at, _ in events)
            ):
                raise ValueError("unowned or stale exposure")
            if sides:
                mode, lev = self.account.binding.settings.config()
                if mode != "ISOLATED" or len(sides) != 1 or lev != self.saved[0][next(iter(sides))]:
                    raise ValueError("position leverage mismatch")
            self.exit_only = True
        self.idle = None if active else (self.clock(), state, cash)
        self.failed = False

    def flat_cadence_until(self):
        """Grant a short reader-only cadence lease from verified idle state."""
        if self.failed or self.stop.is_set() or not self.idle or self.long_order or self.exit_only:
            return 0
        stamp, state, cash = self.idle
        if (
            not 0 <= self.clock() - stamp < 60000
            or any(state.get("positions", {}).values())
            or any(state.get("pending_orders", {}).values())
            or any(state.get("pending_reductions", {}).values())
            or cash["working"]
            or cash["free_base"]
            or self.future.position()
            or self.spot.balances()[0]
            or self.future.book.unresolved()
            or self.db.execute("SELECT 1 FROM intents WHERE state IN ('uncertain','NEW','PARTIALLY_FILLED')").fetchone()
            or self.spot.db.execute("SELECT 1 FROM spot WHERE terminal=0").fetchone()
            or self.db.execute("SELECT 1 FROM decisions WHERE status!='complete'").fetchone()
            or self.future.slot is None
            or self.future.slot.ledger.pending_client_id("incumbent", SYMBOL) is not None
            or self.account.binding.stable() is not True
        ):
            return 0
        return stamp + 60000

    def _defer_flat_read(self, exc):
        # Called only from read-only flat maintenance, before a decision starts.
        # Never convert a pending reservation, unknown order or open exposure
        # to a reconnectable failure. A new session must reverify the account.
        if (
            not self.idle
            or self.long_order
            or self.exit_only
            or self.future.position()
            or self.spot.balances()[0]
            or self.future.book.unresolved()
            or self.db.execute(
                "SELECT 1 FROM intents WHERE state IN ('uncertain','NEW','PARTIALLY_FILLED')"
            ).fetchone()
            or self.spot.db.execute("SELECT 1 FROM spot WHERE terminal=0").fetchone()
            or self.db.execute("SELECT 1 FROM decisions WHERE status!='complete'").fetchone()
            or self.future.slot is None
            or self.future.slot.ledger.pending_client_id("incumbent", SYMBOL) is not None
            or self.account.binding.stable() is not True
        ):
            self.idle = None
            raise exc
        self.idle = None
        raise FlatReadCooldown("flat account refresh blocked before transport") from exc

    def refresh_flat(self, baseline):
        """Owner thread only. Shift flat GETs away from the minute close."""
        if self.failed or self.stop.is_set() or not self.idle or self.long_order or self.exit_only:
            return
        now = self.clock()
        slot = now // 10000 * 10000
        phase = slot % 60000
        if phase not in (10000, 40000) or now - slot >= 3500 or self.refresh_slot == slot:
            return
        # During warmup there is no decision. Thereafter yield to the native
        # ten-second decision and release the reader before making any GET.
        if self.last != baseline and self.last != slot:
            return
        self.refresh_slot = slot
        stamp, state, _ = self.idle
        self.account.since = max(self.account.since, now - 23 * 3600000)
        try:
            if phase == 10000:
                cash = self.account.cash_snapshot(max_age_ms=FLAT_SPOT_CHECK_MS)
            else:
                stamp = now
                state, events, cash = self.account.snapshot(
                    1, self.funding(), spot_max_age_ms=FLAT_SPOT_CHECK_MS
                )
                if (
                    events
                    or any(state["positions"].values())
                    or any(state["pending_orders"].values())
                ):
                    raise ValueError("unexpected futures activity while flat")
        except SharedCooldown as exc:
            self._defer_flat_read(exc)
        except BaseException:
            self.idle = None
            raise
        self.idle = None
        if cash["working"] or cash["free_base"]:
            raise ValueError("unexpected spot activity while flat")
        self.idle = stamp, state, cash
        print("FLAT_REFRESH", phase, self.clock() - now, flush=True)

    def shutdown(self, *, reconnecting=False):
        """Cancel only this strategy's opening orders. Keep protective exits."""
        import json
        from .spot import PAIR

        self.failed = True
        errors = []
        if not self.account.binding.stable():
            raise ValueError("lost recovery scope")
        for (key,) in self.db.execute(
            "SELECT id FROM intents WHERE state IN ('NEW','PARTIALLY_FILLED','uncertain')"
        ).fetchall():
            try:
                q = self.future.book._intent(key)[0]
                if q["reduceOnly"] == "false":
                    result, _ = self.future.cancel(key)
                    if not result.can_release_order:
                        raise ValueError("opening order unresolved")
                elif q["reduceOnly"] != "true":
                    raise ValueError("unknown reduction flag")
            except Exception as e:
                errors.append(e)
        for key, intent in self.spot.db.execute(
            "SELECT id,intent FROM spot WHERE terminal=0"
        ).fetchall():
            try:
                q = json.loads(intent)
                if (
                    q["symbol"] != PAIR
                    or q["newClientOrderId"] != key
                    or q["side"] not in ("BUY", "SELL")
                ):
                    raise ValueError("invalid spot intent")
                if q["side"] == "BUY" and not self.spot.cancel(key):
                    raise ValueError("opening order unresolved")
            except Exception as e:
                errors.append(e)
        self.recover()
        if errors:
            raise RuntimeError("opening order shutdown incomplete") from errors[0]
        if not reconnecting and (self.future.position() or self.spot.balances()[0]):
            raise RuntimeError("exposure remains after shutdown")

    def cancel_working(self):
        keys = list(
            self.db.execute("SELECT id FROM intents WHERE state IN ('NEW','PARTIALLY_FILLED')")
        )
        for (key,) in keys:
            result, _ = self.future.cancel(key)
            if not result.can_release_order:
                raise ValueError("cancel not terminal")
        for (key,) in self.spot.db.execute("SELECT id FROM spot WHERE terminal=0").fetchall():
            if not self.spot.cancel(key):
                raise ValueError("spot cancel pending")
        self.recover()

    def __call__(self, stream, tick, mark):
        if self.failed or tick <= self.last or self.stop.is_set():
            raise ValueError("clock blocked")
        age = self.clock() - tick
        if age < 0:
            raise ValueError("future clock")
        if age >= 5000:
            raise ExpiredInput(age)
        self.failed = True
        if self.saved is not None:
            restore(stream, self.saved, self.last)
            self.saved = None
        self.recover()
        self.account.since = max(self.account.since, self.clock() - 23 * 3600000)
        cached = self.idle is not None and 0 <= tick - self.idle[0] < 60000
        if cached:
            _, state, cash = self.idle
            state = dict(state, previous_mark_closes={KEY: float(mark)})
            events = []
        else:
            state, events, cash = self.account.snapshot(mark, self.funding())
            if (
                not events
                and not cash["working"]
                and not cash["free_base"]
                and not any(state["positions"].values())
                and not any(state["pending_orders"].values())
            ):
                self.idle = (tick, state, cash)
            else:
                self.idle = None
        if (
            cash["free_base"]
            and not cash["working"]
            and not state["positions"].get(KEY, {}).get("LONG")
            and not (
                self.long_order
                and self.long_order[1]["side"] == "sell"
                and self.clock() < self.long_order[1]["expire_at_ms"]
            )
        ):
            raise ValueError("unmatched spot inventory")
        if (
            self.exit_only
            and not events
            and not any(state["positions"].values())
            and not any(state["pending_orders"].values())
            and not cash["working"]
            and not cash["free_base"]
        ):
            self.exit_only = False
        self.db.execute("INSERT INTO decisions VALUES(?,'started')", (tick,))
        cursor, change = notify_fills(stream, tick, state, events, self.account.cursor)
        if not change:
            change = stream.decide(tick, state)
        else:
            stream.last = tick
        self.account.cursor = cursor
        if change:
            self.idle = None
            if cached:
                fresh, new, cash = self.account.snapshot(mark, self.funding(), force_spot=True)
                if (
                    new
                    or cash["working"]
                    or cash["free_base"]
                    or any(fresh["positions"].values())
                    or any(fresh["pending_orders"].values())
                    or fresh["available_cash"] < state["available_cash"]
                    or fresh["equity"] < state["equity"]
                ):
                    raise ValueError("idle account changed")
                state = fresh
            self.replace(stream, tick, mark, state, cash, cursor, change)
        elif self.long_order is not None and not cash["working"]:
            self.follow_long()
        snapshot = capture(stream.engine, self.long_order, tick, cursor)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute("INSERT OR REPLACE INTO native_checkpoint VALUES(1,?,?)", snapshot)
            self.db.execute("INSERT OR REPLACE INTO checkpoints VALUES(1,?,?)", (cursor, tick))
            self.db.execute("UPDATE decisions SET status='complete' WHERE t=?", (tick,))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        self.account.cursor = cursor
        self.last = tick
        self.failed = False

    def replace(self, stream, tick, mark, state, cash, cursor, change):
        if set(change) != {KEY} or len(change[KEY]) != 1:
            raise ValueError("ambiguous change")
        ((side, order),) = change[KEY].items()
        if side not in ("LONG", "SHORT") or any(
            k != side for k in state["pending_orders"].get(KEY, {})
        ):
            raise ValueError("wrong cancellation side")
        held = self.future.position()
        if self.exit_only and order is not None:
            primary = order.get("primary", order)
            if (
                not held
                or (held > 0) != (side == "LONG")
                or amount(primary["target_quantity"]) >= abs(held)
            ):
                print("RECOVERY_NO_INCREASE", flush=True)
                return
        if state["pending_orders"].get(KEY) or cash["working"]:
            old_spot = self.spot.balances()
            self.cancel_working()
            state, events, cash = self.account.snapshot(mark, self.funding())
            if (
                held != self.future.position()
                or self.spot.balances() != old_spot
                or cash["working"]
                or any(state["pending_orders"].values())
                or any(i > (cursor if cursor is not None else -1) for i, _, _ in events)
            ):
                raise ValueError("execution during cancellation")
        # Superseded instructions cannot create a later spot entry.
        self.long_order = None
        if order is None:
            return
        if "primary" in order and order.get("resting_reduction") is None:
            change = {KEY: {side: order["primary"]}}
        plans = instructions(stream, state, change)
        for event in plans:
            if self.stop.wait(max(0, (event["active_after_ms"] - self.clock()) / 1000)):
                raise ValueError("stopping")
            before = self.db.execute("SELECT coalesce(max(rowid),0) FROM intents").fetchone()[0]
            try:
                now = self.clock()
                if now >= event["expire_at_ms"]:
                    raise BeforeSubmitExpiry(now)
                if now < event["active_after_ms"]:
                    raise ValueError("premature execution")
                if event["entry_leverage"] is not None and self.cutover() is not True:
                    raise ValueError("cutover lost")
                self.route.dispatch(event)
            except BeforeSubmitExpiry as exc:
                if (
                    held
                    or self.exit_only
                    or len(plans) != 1
                    or event["entry_leverage"] is None
                    or event["expire_at_ms"] <= event["active_after_ms"]
                    or exc.args[0] < event["expire_at_ms"]
                    or cash["working"]
                    or cash["free_base"]
                    or any(state["positions"].values())
                    or any(state["pending_orders"].values())
                    or self.db.execute("SELECT 1 FROM intents WHERE rowid>?", (before,)).fetchone()
                ):
                    raise
                self.db.execute(
                    "INSERT INTO skipped_entries VALUES(?,?,?,?)",
                    (tick, side, event["expire_at_ms"], exc.args[0]),
                )
                print("SKIP_EXPIRED_ENTRY", tick, side, exc.args[0] - tick, flush=True)
                return
            self.recover()
            if side == "LONG":
                ((key,),) = self.db.execute(
                    "SELECT id FROM intents WHERE rowid>?", (before,)
                ).fetchall()
                self.long_order = key, event, held, D(0)
                self.follow_long()

    def follow_long(self):
        if self.long_order is None:
            return
        key, event, held, seen = self.long_order
        q, status, _ = self.future.book._intent(key)
        buy = event["side"] == "buy"
        sign = 1 if buy else -1
        total = sum((f.quantity for f in self.future.book.fills(key).values()), D(0))
        if (
            q["side"] != event["side"].upper()
            or q["reduceOnly"] != ("false" if buy else "true")
            or status == "uncertain"
            or not 0 <= seen <= total <= amount(event["quantity"])
            or held + sign * total != self.future.position()
            or held + sign * total < 0
        ):
            raise ValueError("unreconciled long fill")
        if self.clock() >= event["expire_at_ms"]:
            self.long_order = None
            if total != seen:
                print("SPOT_EXPIRED_DELTA", flush=True)
            return
        if self.exit_only and buy:
            return
        if total > seen:
            leg = dict(
                event,
                quantity=str(total - seen),
                tape_order_id=f"{event['tape_order_id']}/{key}/{total}",
            )
            if self.mirror(leg, held + sign * seen):
                self.long_order = key, event, held, total
        if status not in ("NEW", "PARTIALLY_FILLED"):
            self.long_order = None

    def mirror(self, event, held):
        cash = spot_state(self.spot, self.account.since)
        if cash["working"]:
            raise ValueError("spot order pending")
        bid, ask, at = self.book()
        leg = spot_leg(event, held, cash["free_base"], cash["free_cash"], ask)
        if leg is None:
            print("SPOT_BELOW_MINIMUM", flush=True)
            return False
        self.spot.submit(
            leg,
            bid=bid,
            ask=ask,
            free_cash=cash["free_cash"],
            free_base=cash["free_base"],
            available_budget=SPOT_RESERVED,
            observed_ms=at,
            cutover=self.cutover(),
            feed_ok=not self.stop.is_set(),
        )
        return True

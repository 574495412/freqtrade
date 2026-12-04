"""Read the active ECS futures worker and reconcile regular orders and positions."""

import json
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import psutil

from deploy.live_prepare_20261109.notification_monitor import HEARTBEAT_MAX_AGE, TZ
from deploy.nfi80_rebuy_cap_paper.cutover import ACCOUNT, UNIT, VERSION_SUFFIX, property_value
from deploy.runtime_recovery_20261111.preflight import observe


HEARTBEAT = re.compile(
    r"Bot heartbeat\. PID=(?P<pid>\d+), "
    r"version='(?P<engine>[\w.+-]+), strategy_version: (?P<strategy>[\w.+-]+)', "
    r"state='(?P<state>[A-Z_]+)'$"
)
TAIL_RISK_SUFFIX = "-native_v4_first_rebuy_partial"


def latest_heartbeat(log_path, pid, started, now):
    with log_path.open("rb") as log:
        log.seek(0, 2)
        log.seek(max(0, log.tell() - 2 * 1024 * 1024))
        lines = log.read().decode(errors="replace").splitlines()

    for line in reversed(lines):
        match = HEARTBEAT.search(line)
        if not match or int(match["pid"]) != pid:
            continue
        try:
            observed = datetime.strptime(line[:23], "%Y-%m-%d %H:%M:%S,%f").replace(tzinfo=TZ)
        except ValueError:
            continue
        seconds = observed.timestamp()
        if seconds >= started - 2 and 0 <= now - seconds <= HEARTBEAT_MAX_AGE:
            return {
                "pid": pid,
                "observed_at_utc": observed.astimezone(UTC).isoformat(),
                "engine_version": match["engine"],
                "strategy_version": match["strategy"],
                "state": match["state"],
            }
    raise ValueError("No fresh heartbeat for the active systemd process")


def inspect_target():
    if property_value(UNIT, "ActiveState") != "active":
        raise ValueError("The futures service is not active")
    pid = int(property_value(UNIT, "MainPID"))
    if pid <= 0:
        raise ValueError("The active service has no valid main PID")
    started = psutil.Process(pid).create_time()
    log = ACCOUNT / "freqtrade.log"
    observed = latest_heartbeat(log, pid, started, datetime.now(UTC).timestamp())
    if observed["state"] != "RUNNING":
        raise ValueError("The futures worker did not report RUNNING")
    if not observed["strategy_version"].endswith(
        (VERSION_SUFFIX, VERSION_SUFFIX + TAIL_RISK_SUFFIX)
    ):
        raise ValueError(
            "The active strategy version is outside the verified 14-slot release family"
        )

    with TemporaryDirectory(prefix="nfi-risk-ecs-readonly-") as directory:
        account = observe("futures", Path(directory))
    if (
        int(property_value(UNIT, "MainPID")) != pid
        or psutil.Process(pid).create_time() != started
        or property_value(UNIT, "ActiveState") != "active"
    ):
        raise ValueError("The futures worker changed during read-only reconciliation")
    heartbeat = latest_heartbeat(log, pid, started, datetime.now(UTC).timestamp())
    if (
        heartbeat["state"] != "RUNNING"
        or heartbeat["strategy_version"] != observed["strategy_version"]
    ):
        raise ValueError("The active strategy changed during read-only reconciliation")
    return {
        "worker": heartbeat,
        "account_observed_at_utc": account["checked_at_utc"],
        "positions_reconciled": len(account["positions_reconciled"]),
        "regular_open_orders": account["exchange_open_order_count"],
        "native_open_trades": account["native_open_trade_count"],
        "api_methods": account["methods"],
        "orders_submitted": account["orders_submitted"],
        "orders_cancelled": account["orders_cancelled"],
    }


def main():
    try:
        print(json.dumps(inspect_target()))
    except (ValueError, OSError, psutil.Error, subprocess.SubprocessError) as error:
        # Transport exceptions can embed signed request parameters in their text.
        raise SystemExit(f"Read-only ECS target check failed: {type(error).__name__}") from None


if __name__ == "__main__":
    main()

"""Switch the existing 14-slot worker to the qualified V4 risk strategy."""

import argparse
import fcntl
import json
import os
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from time import monotonic, sleep
from traceback import extract_tb

import psutil

from deploy.nfi80_rebuy_cap_paper import cutover as incumbent
from deploy.nfi80_rebuy_cap_paper.live_target_probe import (
    TAIL_RISK_SUFFIX,
    inspect_target,
    latest_heartbeat,
)
from research.crypto.nfi_execution_parity_20261130.replay import read


MODULE = "deploy.nfi80_rebuy_cap_paper.live_tail_risk_cutover"
RELEASE = Path(__file__).resolve().parents[2]
DROPIN = incumbent.DROPIN.with_name("96-nfi-tail-risk.conf")
STRATEGY = "NFIManualFlatBoostTailRisk"
VARIANT = "native_v4_first_rebuy_partial"


def load_setup(path):
    if not path.is_file() or path.stat().st_mode & 0o022:
        raise ValueError("The release setup must be a protected regular file")
    setup = json.loads(path.read_text())
    qualification = read(setup["historical_qualification"])
    required = {f"{phase}/{fee}bp" for phase in ("primary", "stress") for fee in (8, 15)}
    if (
        qualification["variant"] != VARIANT
        or qualification["orders_enabled"] is not False
        or qualification["primary_passed"] is not True
        or qualification["stress_passed"] is not True
        or set(qualification["verified_historical_cases"]) != required
    ):
        raise ValueError("The original four native history cases must qualify before cutover")
    if not qualification["forward_completed"]:
        waiver = read(setup["forward_waiver"])
        if (
            waiver["variant"] != VARIANT
            or waiver["paired_history"]["registration"] != qualification["registration"]
            or waiver["forward_validation"]["status"] != "waived_for_this_release"
        ):
            raise ValueError("The candidate lacks a matching forward-validation waiver")
    directory = Path(setup["journal_dir"]).resolve(strict=True)
    if not directory.is_dir() or directory.stat().st_mode & 0o077:
        raise ValueError("The verified wallet journal must be private")
    return setup, directory


def worker_overlay(path, *, initial_state):
    from deploy.nfi80_rebuy_cap_paper.live_wallet_observer import account_scope, config_for_observer

    setup, journal = load_setup(path)
    inputs = {
        "historical_qualification": setup["historical_qualification"],
        "journal_dir": str(journal),
        "account_scope": account_scope(config_for_observer(incumbent.ACCOUNT)),
    }
    if "opening_reconstruction" in setup:
        inputs["opening_reconstruction"] = setup["opening_reconstruction"]
    return {
        "strategy": STRATEGY,
        "max_open_trades": 14,
        "initial_state": initial_state,
        "nfi_live_risk": inputs,
    }


def require_open_trade_anchors(ledger, reconstructed=None):
    from deploy.nfi80_rebuy_cap_paper.live_wallet_observer import read_native_positions
    from deploy.nfi80_rebuy_cap_paper.strategy.NFIManualFlatBoostTailRisk import (
        ENTRY_NAV,
        validated_opening_nav,
    )

    longs = [trade for trade in read_native_positions(ledger) if not trade.is_short]
    if not longs:
        return
    with closing(sqlite3.connect(f"{ledger.resolve().as_uri()}?mode=ro", uri=True)) as reader:
        for trade in longs:
            stored = reader.execute(
                "SELECT cd_value FROM trade_custom_data WHERE ft_trade_id = ? AND cd_key = ?",
                (trade.id, ENTRY_NAV),
            ).fetchone()
            anchor = json.loads(stored[0]) if stored else (reconstructed or {}).get(str(trade.id))
            if anchor is None:
                raise ValueError("An existing long lacks its verified opening wallet mark")
            validated_opening_nav(trade, anchor)


def verify_runtime(path):
    if (
        RELEASE == incumbent.ROOT
        or (RELEASE / "user_data/deployment").resolve() != incumbent.DEPLOYMENT.resolve()
    ):
        raise ValueError("The release must use the same deployment state as the existing worker")
    if incumbent.output("git", "-C", str(RELEASE), "status", "--porcelain"):
        raise ValueError("The risk release checkout must be clean")
    expected = json.loads(path.read_text())["release_commit"]
    if incumbent.output("git", "-C", str(RELEASE), "rev-parse", "HEAD") != expected:
        raise ValueError("The candidate revision differs from the approved release")
    for name in incumbent.UPSTREAM:
        if incumbent.digest(incumbent.ROOT / name) != incumbent.digest(RELEASE / name):
            raise ValueError(f"The predecessor strategy source differs: {name}")
    # Verify the incumbent's Linux manifests against its own install. The new checkout
    # is pinned separately and uses the same verified account and request-guard paths.
    incumbent.output(
        str(incumbent.PYTHON),
        "-B",
        "-c",
        "from deploy.mainnet_100_20261109.manual import verify; verify()",
    )


def check(path):
    from deploy.nfi80_rebuy_cap_paper.strategy.NFIManualFlatBoostTailRisk import (
        read_opening_reconstruction,
    )
    from deploy.nfi80_selected.strategy.NFISelectedPaper import snapshot_pairs
    from freqtrade.configuration import remove_exchange_credentials
    from freqtrade.configuration.config_validation import validate_config_consistency
    from freqtrade.enums import RunMode
    from freqtrade.resolvers import StrategyResolver
    from research.crypto.nfi_tail_risk_20261201.first_rebuy_forward_marks import STEP, utc_clock
    from research.crypto.nfi_tail_risk_20261201.first_rebuy_live_feed import LiveWalletJournal

    verify_runtime(path)
    config = incumbent.settings()
    now = datetime.now(UTC)
    if not snapshot_pairs(config["daily_snapshot_file"], now, config["daily_policy_sha256"]):
        raise ValueError("A current native pair selection is required")
    overlay = worker_overlay(path, initial_state="stopped")
    directory = Path(overlay["nfi_live_risk"]["journal_dir"])
    scope = overlay["nfi_live_risk"]["account_scope"]
    journal = LiveWalletJournal(directory, scope)
    if journal.read(utc_clock(now).floor(STEP) - STEP) is None:
        raise ValueError("No verified wallet basis at the preceding five-minute boundary")
    reconstructed = read_opening_reconstruction(
        overlay["nfi_live_risk"].get("opening_reconstruction"), scope
    )
    require_open_trade_anchors(incumbent.ACCOUNT / "trades.sqlite", reconstructed)
    with TemporaryDirectory(prefix="nfi-risk-cutover-check-") as scratch:
        for key in ("api_server", "telegram", "webhook"):
            config.pop(key, None)
        config.update(
            overlay,
            user_data_dir=Path(scratch),
            runmode=RunMode.LIVE,
            strategy_path=str(Path(__file__).parent / "strategy"),
        )
        remove_exchange_credentials(config["exchange"], True)
        strategy = StrategyResolver.load_strategy(config)
        validate_config_consistency(config)
        if type(strategy).__name__ != STRATEGY:
            raise ValueError("Native resolution did not select the qualified risk strategy")
        strategy._attach_configured_journal()


def conditional_orders():
    from deploy.nfi80_rebuy_cap_paper.live_wallet_observer import config_for_observer
    from freqtrade.exchange.binance import Binance
    from freqtrade.resolvers import ExchangeResolver

    exchange = ExchangeResolver.load_exchange(
        config_for_observer(incumbent.ACCOUNT), validate=False
    )
    try:
        if not isinstance(exchange, Binance):
            raise ValueError("The existing Binance adapter is required")
        return exchange.count_open_futures_algo_orders()
    finally:
        exchange.close()


def observe_account():
    from deploy.runtime_recovery_20261111.preflight import observe as reconcile_account

    with TemporaryDirectory(prefix="nfi-risk-cutover-account-") as directory:
        report = reconcile_account("futures", Path(directory))
    return {
        "regular_open_orders": report["exchange_open_order_count"],
        "conditional_open_orders": conditional_orders(),
        "positions_reconciled": len(report["positions_reconciled"]),
    }


def observe():
    result = inspect_target()
    result["conditional_open_orders"] = conditional_orders()
    if int(incumbent.property_value(incumbent.UNIT, "MainPID")) != result["worker"]["pid"]:
        raise ValueError("The futures process changed during conditional-order reconciliation")
    return result


def as_worker_user(*args):
    return subprocess.check_output(
        ["runuser", "-u", "freqtrade", "--", str(incumbent.PYTHON), "-B", "-m", MODULE, *args],
        cwd=RELEASE,
        text=True,
        timeout=180,
    ).strip()


def wait_running(previous_pid, suffix):
    end = monotonic() + incumbent.STARTUP_HEARTBEAT_TIMEOUT_SECONDS
    while monotonic() < end:
        pid = int(incumbent.property_value(incumbent.UNIT, "MainPID"))
        state = incumbent.property_value(incumbent.UNIT, "ActiveState")
        if state in {"failed", "inactive"}:
            raise ValueError("Futures service exited before a fresh heartbeat")
        if pid > 0 and pid != previous_pid:
            try:
                stamp = latest_heartbeat(
                    incumbent.ACCOUNT / "freqtrade.log",
                    pid,
                    psutil.Process(pid).create_time(),
                    datetime.now(UTC).timestamp(),
                )
            except (FileNotFoundError, ValueError, psutil.NoSuchProcess):
                stamp = None
            if stamp and stamp["state"] == "RUNNING" and stamp["strategy_version"].endswith(suffix):
                return pid
        sleep(3)
    raise TimeoutError("No fresh heartbeat for the expected futures strategy")


def _quoted(text):
    return json.dumps(str(text).replace("%", "%%").replace("$", "$$"), ensure_ascii=False)


def dropin_contents(path):
    argv = [incumbent.PYTHON, "-B", "-m", MODULE, "--worker", "futures", "--setup", path]
    # WorkingDirectory consumes a literal path. ExecStart parses a quoted argument list.
    working_directory = str(RELEASE).replace("%", "%%")
    if not RELEASE.is_absolute() or "\n" in working_directory or "\r" in working_directory:
        raise ValueError("Invalid systemd working directory")
    return (
        f"[Service]\nWorkingDirectory={working_directory}\nExecStart=\nExecStart="
        + " ".join(map(_quoted, argv))
        + "\n"
    )


def verified_dropin(path):
    contents = dropin_contents(path)
    with TemporaryDirectory(prefix="nfi-risk-unit-check-") as scratch:
        unit = Path(scratch) / "nfi-risk-unit-check.service"
        unit.write_text(contents)
        subprocess.run(
            ["systemd-analyze", "verify", str(unit)],
            check=True,
            capture_output=True,
            timeout=30,
        )
    return contents


def error_location(error):
    source = extract_tb(error.__traceback__)[-1]
    return f"{Path(source.filename).name}:{source.lineno}"


def activate(path):
    incumbent.require(
        os.geteuid() == 0 and incumbent.ADMISSION.is_file(),
        "Root and existing service admission are required",
    )
    incumbent.require(not DROPIN.exists(), "The risk drop-in is already installed")
    contents = verified_dropin(path)
    as_worker_user("--check", "--setup", str(path))
    before = json.loads(as_worker_user("--observe"))
    version = before["worker"]["strategy_version"]
    incumbent.require(
        version.endswith(incumbent.VERSION_SUFFIX),
        "The incumbent 14-slot strategy is not the active predecessor",
    )
    incumbent.require(
        not (before["regular_open_orders"] or before["conditional_open_orders"]),
        "Existing regular and conditional orders must settle before restarting",
    )
    old_pid = before["worker"]["pid"]
    spot_pid = int(incumbent.property_value(incumbent.SPOT, "MainPID"))
    incumbent.require(spot_pid > 0, "The existing spot worker must be running")
    report = {"before": before, "spot_pid": spot_pid, "status": "ACTIVATION_FAILED"}
    folder = Path(mkdtemp(prefix="nfi-risk-switch-", dir=incumbent.DEPLOYMENT))
    stop_requested = False
    installed = False
    try:
        incumbent.require(
            int(incumbent.property_value(incumbent.UNIT, "MainPID")) == old_pid,
            "The incumbent changed before the switch",
        )
        stop_requested = True
        incumbent.systemctl("stop", incumbent.UNIT)
        incumbent.require(
            int(incumbent.property_value(incumbent.UNIT, "MainPID")) == 0,
            "The incumbent did not stop",
        )
        after_stop = json.loads(as_worker_user("--observe-account"))
        incumbent.require(
            not (after_stop["regular_open_orders"] or after_stop["conditional_open_orders"]),
            "New order during shutdown",
        )
        as_worker_user("--check", "--setup", str(path))
        report["ledger_backup_sha256"] = incumbent.backup_ledger(folder / "trades.sqlite")
        report["before_new_worker"] = after_stop
        DROPIN.parent.mkdir(parents=True, exist_ok=True)
        with DROPIN.open("x") as target:
            installed = True
            target.write(contents)
        incumbent.systemctl("daemon-reload")
        incumbent.require(
            MODULE in incumbent.property_value(incumbent.UNIT, "ExecStart"),
            "systemd did not apply the risk worker drop-in",
        )
        incumbent.systemctl("start", incumbent.UNIT)
        report["new_pid"] = wait_running(old_pid, TAIL_RISK_SUFFIX)
        report["after"] = json.loads(as_worker_user("--observe"))
        after = report["after"]["worker"]
        incumbent.require(
            after["pid"] == report["new_pid"]
            and after["strategy_version"].endswith(TAIL_RISK_SUFFIX),
            "Risk worker changed during post-start reconciliation",
        )
        incumbent.require(
            spot_pid == int(incumbent.property_value(incumbent.SPOT, "MainPID")),
            "The spot process changed",
        )
        report["status"] = "RUNNING"
    except BaseException as error:
        report["failure"] = type(error).__name__
        report["failure_location"] = error_location(error)
        try:
            if installed:
                incumbent.systemctl("stop", incumbent.UNIT)
                DROPIN.unlink()
                incumbent.systemctl("daemon-reload")
            if stop_requested and int(incumbent.property_value(incumbent.UNIT, "MainPID")) == 0:
                incumbent.exchange_status()
                incumbent.systemctl("reset-failed", incumbent.UNIT)
                incumbent.systemctl("start", incumbent.UNIT)
                report["restored_pid"] = wait_running(old_pid, version)
        except Exception as rollback_error:
            report["rollback_failure"] = type(rollback_error).__name__
            report["rollback_failure_location"] = error_location(rollback_error)
        raise
    finally:
        result = folder / "result.json"
        result.write_text(json.dumps(report, indent=2) + "\n")
        print(result, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    for mode in ("check", "observe", "observe-account", "activate"):
        modes.add_argument(f"--{mode}", action="store_true")
    modes.add_argument("--worker", choices=("futures",))
    parser.add_argument("--setup", type=Path)
    args = parser.parse_args()
    try:
        if args.observe:
            print(json.dumps(observe()))
            return
        if args.observe_account:
            print(json.dumps(observe_account()))
            return
        if args.setup is None:
            parser.error("--setup is required for this action")
        setup = args.setup.resolve(strict=True)
        if args.check:
            check(setup)
        elif args.worker:
            os.chdir(incumbent.ROOT)
            incumbent.worker(
                worker_overlay(setup, initial_state="running"),
                verify_profile=lambda: verify_runtime(setup),
            )
        else:
            fd = os.open(
                "/run/lock/freqtrade-nfi-cutover.lock",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                0o600,
            )
            with os.fdopen(fd, "r+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                activate(setup)
    except Exception as error:
        location = error_location(error)
        raise SystemExit(
            f"Tail-risk cutover command failed: {type(error).__name__} at {location}"
        ) from None


if __name__ == "__main__":
    main()

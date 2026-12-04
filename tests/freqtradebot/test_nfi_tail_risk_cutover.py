import json
import sqlite3
from types import SimpleNamespace

import pandas as pd
import pytest

from deploy.nfi80_rebuy_cap_paper import live_tail_risk_cutover as risk
from deploy.nfi80_rebuy_cap_paper import live_wallet_observer
from deploy.nfi80_rebuy_cap_paper.strategy.NFIManualFlatBoostTailRisk import (
    ENTRY_NAV,
    read_opening_reconstruction,
)
from research.crypto.nfi_execution_parity_20261130.replay import save


@pytest.fixture
def target(monkeypatch, tmp_path):
    previous_config = tmp_path / "95-incumbent.conf"
    previous_config.write_text("existing-worker\n")
    dropin = tmp_path / "96-risk.conf"
    admission = tmp_path / "admission"
    admission.touch()
    old_version = "v18.0.146-manual-flatboost-available-balance" + risk.incumbent.VERSION_SUFFIX
    state = {"pid": 20, "spot": 10, "events": [], "algo": 0}

    def property_value(unit, field):
        if field == "ExecStart":
            return risk.MODULE if dropin.exists() else "incumbent-worker"
        assert field == "MainPID"
        return str(state["pid"] if unit == risk.incumbent.UNIT else state["spot"])

    def systemctl(*args):
        state["events"].append(args)
        assert risk.incumbent.SPOT not in args
        if args[0] == "stop":
            state["pid"] = 0
        elif args[0] == "start":
            state["pid"] = 21 if dropin.exists() else 22

    def as_worker_user(action, *args):
        if action == "--check":
            return ""
        account = {
            "positions_reconciled": 2,
            "regular_open_orders": 0,
            "conditional_open_orders": state["algo"],
        }
        if action == "--observe":
            tail_risk = risk.TAIL_RISK_SUFFIX if dropin.exists() else ""
            account["worker"] = {"pid": state["pid"], "strategy_version": old_version + tail_risk}
        return json.dumps(account)

    def wait_running(old_pid, suffix):
        assert old_pid == 20
        if suffix == risk.TAIL_RISK_SUFFIX and state.get("startup_failure"):
            raise TimeoutError()
        if not dropin.exists():
            assert suffix == old_version
        return state["pid"]

    monkeypatch.setattr(risk, "DROPIN", dropin)
    monkeypatch.setattr(risk, "verified_dropin", risk.dropin_contents)
    monkeypatch.setattr(risk, "as_worker_user", as_worker_user)
    monkeypatch.setattr(risk, "wait_running", wait_running)
    monkeypatch.setattr(risk.os, "geteuid", lambda: 0)
    monkeypatch.setattr(risk.incumbent, "ADMISSION", admission)
    monkeypatch.setattr(risk.incumbent, "DEPLOYMENT", tmp_path)
    monkeypatch.setattr(risk.incumbent, "property_value", property_value)
    monkeypatch.setattr(risk.incumbent, "systemctl", systemctl)
    monkeypatch.setattr(risk.incumbent, "backup_ledger", lambda _: "test-ledger-sha")
    monkeypatch.setattr(risk.incumbent, "exchange_status", lambda: {"positions": 2, "orders": 0})
    return state, dropin, previous_config


def test_risk_release_uses_separate_dropin_and_preserves_the_incumbent(target, tmp_path):
    state, dropin, previous_config = target
    setup = tmp_path / "operator setup.json"
    risk.activate(setup)
    data = json.loads(next(tmp_path.glob("nfi-risk-switch-*/result.json")).read_text())
    assert previous_config.read_text() == "existing-worker\n"
    assert json.dumps(str(setup)) in dropin.read_text()
    assert f"WorkingDirectory={risk.RELEASE}" in dropin.read_text().splitlines()
    assert data["before_new_worker"]["positions_reconciled"] == 2
    assert data["status"] == "RUNNING"
    assert data["new_pid"] == 21 and state["spot"] == 10


def test_failed_risk_worker_rolls_back_to_incumbent_without_reverting_ledger(target, tmp_path):
    state, dropin, previous_config = target
    state["startup_failure"] = True
    with pytest.raises(TimeoutError):
        risk.activate(tmp_path / "setup.json")
    data = json.loads(next(tmp_path.glob("nfi-risk-switch-*/result.json")).read_text())
    assert not dropin.exists()
    assert previous_config.read_text() == "existing-worker\n"
    assert data["status"] == "ACTIVATION_FAILED"
    assert data["restored_pid"] == 22
    assert data["ledger_backup_sha256"] == "test-ledger-sha"


def test_regression_conditional_orders_prevent_cutover(target, tmp_path):
    state, dropin, _ = target
    state["algo"] = 1
    with pytest.raises(ValueError, match="conditional orders"):
        risk.activate(tmp_path / "setup.json")
    assert state["events"] == []
    assert not dropin.exists()


def test_setup_requires_forward_waiver_for_same_frozen_registration(tmp_path):
    qualification = save(
        tmp_path / "qualification.json",
        {
            "variant": risk.VARIANT,
            "orders_enabled": False,
            "primary_passed": True,
            "stress_passed": True,
            "forward_completed": False,
            "registration": {"sha256": "pinned"},
            "verified_historical_cases": {
                f"{p}/{fee}bp": True for p in ("primary", "stress") for fee in (8, 15)
            },
        },
    )
    waiver = save(
        tmp_path / "waiver.json",
        {
            "variant": risk.VARIANT,
            "paired_history": {"registration": {"sha256": "different"}},
            "forward_validation": {"status": "waived_for_this_release", "completed": False},
        },
    )
    setup = tmp_path / "setup.json"
    save(
        setup,
        {
            "historical_qualification": qualification,
            "forward_waiver": waiver,
            "journal_dir": str(tmp_path),
        },
    )
    with pytest.raises(ValueError, match="matching forward-validation waiver"):
        risk.worker_overlay(setup, initial_state="stopped")


def test_precheck_requires_causal_anchor_for_an_existing_long(monkeypatch, tmp_path):
    ledger = tmp_path / "trades.sqlite"
    opened = pd.Timestamp("2026-12-04T00:05:00Z")
    order = SimpleNamespace(order_filled_utc=opened)
    trade = SimpleNamespace(
        id=17, is_short=False, entry_side="buy", select_filled_orders=lambda _: [order]
    )
    monkeypatch.setattr(live_wallet_observer, "read_native_positions", lambda _: (trade,))
    with sqlite3.connect(ledger) as database:
        database.execute("create table trade_custom_data (ft_trade_id, cd_key, cd_value)")
    with pytest.raises(ValueError, match="lacks its verified opening wallet mark"):
        risk.require_open_trade_anchors(ledger)

    anchor = {"opened": opened.isoformat(), "clock": "2026-12-04T00:00:00+00:00", "nav_usdt": 1000}
    reconstructed = save(
        tmp_path / "reconstruction.json",
        {"account_scope": "verified-account", "anchors": {"17": {**anchor, "nav_usdt": "1000.0"}}},
    )
    with pytest.raises(ValueError, match="another account"):
        read_opening_reconstruction(reconstructed, "different-account")
    risk.require_open_trade_anchors(
        ledger, read_opening_reconstruction(reconstructed, "verified-account")
    )
    with sqlite3.connect(ledger) as database:
        assert database.execute("select count(*) from trade_custom_data").fetchone() == (0,)
    with sqlite3.connect(ledger) as database:
        database.execute(
            "insert into trade_custom_data values (?, ?, ?)", (17, ENTRY_NAV, json.dumps(anchor))
        )
    risk.require_open_trade_anchors(ledger)

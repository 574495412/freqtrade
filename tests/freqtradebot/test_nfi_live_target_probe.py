from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from deploy.nfi80_rebuy_cap_paper import live_target_probe as probe


def heartbeat_at(p, pid, date, *, state="RUNNING", version="v18-manual-14slots-short-rebuy-cap"):
    p.write_text(
        f"{date} - freqtrade.worker - INFO - Bot heartbeat. PID={pid}, "
        f"version='2026.12-dev, strategy_version: {version}', state='{state}'\n"
    )


def test_readonly_probe_excludes_stale_and_unrelated_heartbeats(tmp_path):
    path = tmp_path / "freqtrade.log"
    seen = datetime(2026, 12, 4, 2, 30, tzinfo=UTC).timestamp()
    heartbeat_at(path, 128, "2026-12-04 10:30:00,000")

    with pytest.raises(ValueError, match="No fresh heartbeat"):
        probe.latest_heartbeat(path, 129, seen - 60, seen + 30)
    with pytest.raises(ValueError, match="No fresh heartbeat"):
        probe.latest_heartbeat(path, 128, seen - 60, seen + 181)

    observed = probe.latest_heartbeat(path, 128, seen - 60, seen + 30)
    assert observed["strategy_version"] == "v18-manual-14slots-short-rebuy-cap"
    assert observed["state"] == "RUNNING"


@pytest.mark.parametrize("pid_changed", [False, True])
def test_readonly_probe_detects_replacement_during_account_reconciliation(
    tmp_path, monkeypatch, pid_changed
):
    now = datetime.now(UTC)
    path = tmp_path / "freqtrade.log"
    stamp = now.astimezone(probe.TZ).strftime("%Y-%m-%d %H:%M:%S,%f")[:23]
    heartbeat_at(path, 128, stamp)
    monkeypatch.setattr(probe, "ACCOUNT", tmp_path)
    monkeypatch.setattr(
        probe.psutil, "Process", lambda _: SimpleNamespace(create_time=lambda: now.timestamp() - 60)
    )
    pid = iter(("128", "129" if pid_changed else "128"))
    monkeypatch.setattr(
        probe, "property_value", lambda unit, field: next(pid) if field == "MainPID" else "active"
    )
    monkeypatch.setattr(
        probe,
        "observe",
        lambda *_: {
            "checked_at_utc": now.isoformat(),
            "positions_reconciled": {},
            "native_open_trade_count": 0,
            "exchange_open_order_count": 0,
            "methods": ["GET"],
            "orders_submitted": 0,
            "orders_cancelled": 0,
        },
    )

    if pid_changed:
        with pytest.raises(ValueError, match="changed during read-only reconciliation"):
            probe.inspect_target()
    else:
        result = probe.inspect_target()
        assert result["worker"]["pid"] == 128
        assert result["positions_reconciled"] == 0
        assert result["api_methods"] == ["GET"]

"""Require fresh native analysis for the explicit paused UNI profile."""

import json
from pathlib import Path
import subprocess
import time


def ready(pid, info, ticks, now, env):
    return (
        pid > 0
        and info.get("pid") == pid
        and info.get("pairs") == 1
        and info.get("process_start_ticks") == ticks
        and 0 <= now - info.get("time", 0) < 30
        and b"FREQTRADE__INITIAL_STATE=paused" in env
        and b'FREQTRADE__EXCHANGE__PAIR_WHITELIST=["UNI/USDT"]' in env
        and b'FREQTRADE__PAIRLISTS=[{"method":"StaticPairList"}]' in env
    )


def wait():
    marker = Path(
        "/opt/freqtrade/user_data/deployment/mainnet-100-20261109/spot/analysis-ready.private.json"
    )
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        pid = int(
            subprocess.check_output(
                ["systemctl", "show", "freqtrade-live-spot.service", "-p", "MainPID", "--value"],
                timeout=5,
            )
        )
        proc = Path("/proc") / str(pid)
        try:
            ticks = int((proc / "stat").read_text().rsplit(")", 1)[1].split()[19])
            env = (proc / "environ").read_bytes().split(b"\0")
            if ready(pid, json.loads(marker.read_text()), ticks, time.time(), env):
                return
        except (OSError, ValueError):
            pass
        time.sleep(1)
    raise RuntimeError("fresh paused UNI analysis required")


if __name__ == "__main__":
    wait()

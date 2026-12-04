"""Run the existing native NFI account workflow from a verified flat live boundary."""

import argparse
import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from hashlib import sha256
from math import isfinite
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]


def receipt(path):
    return {"path": str(path), "sha256": sha256(path.read_bytes()).hexdigest()}


def read(reference):
    path = Path(reference["path"])
    if receipt(path) != reference:
        raise ValueError(f"Input changed: {path}")
    return json.loads(path.read_text())


def save(path, data):
    with path.open("x") as output:
        json.dump(data, output, indent=2)
        output.write("\n")
    return receipt(path)


def copy_engine(plan, folder):
    archived = read(plan["engine_manifest"])
    upstream = read(archived["base_manifest"])
    original = Path(plan["engine_source"])
    engine = folder / "engine"
    shutil.copytree(
        ROOT / "freqtrade",
        engine / "freqtrade",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"),
    )
    for name, digest in archived["files"].items():
        target = engine / name
        if not target.is_file() or name in (
            "freqtrade/constants.py",
            "freqtrade/data/dataprovider.py",
        ):
            old = original / name
            if receipt(old)["sha256"] != digest:
                raise ValueError(f"Archived engine dependency changed: {name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(old, target)
    backtesting = engine / "freqtrade/optimize/backtesting.py"
    archived_backtesting = (original / "freqtrade/optimize/backtesting.py").read_text()
    source = backtesting.read_text()
    additions = (
        (
            "            if self.dynamic_pairlist and self.pairlists:\n",
            "                self.dataprovider._set_dataframe_max_date(current_time)\n",
        ),
        (
            "                    trade_dir = self.check_for_trade_entry(row)\n",
            (
                "                    if self.dynamic_pairlist and pair not in pairs:\n"
                "                        trade_dir = None\n"
            ),
        ),
    )
    for boundary, addition in additions:
        if boundary + addition not in archived_backtesting or source.count(boundary) != 1:
            raise ValueError("Archived historical pairlist timing code changed")
        source = source.replace(boundary, boundary + addition)
    backtesting.write_text(source)
    files = {
        str(p.relative_to(engine)): receipt(p)["sha256"] for p in engine.rglob("*") if p.is_file()
    }
    manifest = {
        "commit": archived["commit"],
        "base_manifest": archived["base_manifest"],
        "parent_manifest": plan["engine_manifest"],
        "replay_adapter": receipt(Path(__file__)),
        "files": files,
        "official_unmodified": False,
        "modified_upstream_files": sorted(n for n, h in upstream["files"].items() if files[n] != h),
    }
    return engine, save(folder / "engine-manifest.json", manifest)


def run(registration, opening_path, folder, fee_bps):
    plan = json.loads(registration.read_text())
    opening = json.loads(opening_path.read_text())
    start = datetime.fromisoformat(opening["start_utc"])
    budget = opening["budget_usdt"]
    if (
        opening["opening_strategy_positions"] != 0
        or opening["opening_pending_orders"] != 0
        or not opening["basis"].strip()
        or not isfinite(budget)
        or budget <= 0
        or start.tzinfo is None
        or start.utcoffset() is None
        or start.second
        or start.microsecond
        or start.minute % 5
        or not datetime.fromisoformat(plan["start"])
        <= start
        < datetime.fromisoformat(plan["comparison_end"])
    ):
        raise ValueError("Verified flat venue wallet at a covered 5m boundary is required")
    runner = registration.with_name("runner.py")
    if receipt(runner)["sha256"] != plan["runner_sha256"] or plan["orders_enabled"]:
        raise ValueError("A registered offline native runner is required")
    (candidate,) = plan["candidates"]
    config = read(candidate["config"])
    if "available_capital" in config or config.get("dry_run") is not True:
        raise ValueError("The replay requires native wallet-based sizing in backtest mode")
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    config["dry_run_wallet"] = budget
    engine, manifest = copy_engine(plan, folder)
    start = start.astimezone(UTC).isoformat()
    plan.update(
        engine_source=str(engine),
        engine_manifest=manifest,
        start=start,
        initial_equity_usdt=budget,
        total_cost_bps_per_side=[fee_bps],
        periods=[{"name": "continuous", "start": start, "end": plan["comparison_end"]}],
        candidates=[{**candidate, "config": save(folder / "config.json", config)}],
        opening_evidence=save(folder / "opening.json", opening),
        research_scope="Matched opening wallet; modeled candle fills, not venue execution parity.",
    )
    plan_path = folder / "plan.json"
    save(plan_path, plan)
    command = [
        sys.executable,
        "-B",
        "-c",
        "import runpy,sys; runpy.run_path(sys.argv.pop(1), run_name='__main__')",
        str(runner),
        "--plan",
        str(plan_path),
        "--candidate",
        candidate["name"],
        "--cost-bps",
        str(fee_bps),
        "--output",
        str(folder / "account"),
    ]
    with (folder / "native.log").open("x") as log:
        completion = subprocess.run(
            command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, check=False
        )
    save(
        folder / "completion.json",
        {
            "returncode": completion.returncode,
            "output": str(folder / "account"),
            "completed_at": datetime.now(UTC).isoformat(),
        },
    )
    completion.check_returncode()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registration", type=Path, required=True)
    parser.add_argument("--opening", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fee-bps", type=int, required=True, choices=range(101), metavar="0..100")
    args = parser.parse_args()
    run(args.registration.resolve(), args.opening.resolve(), args.output.resolve(), args.fee_bps)


if __name__ == "__main__":
    main()

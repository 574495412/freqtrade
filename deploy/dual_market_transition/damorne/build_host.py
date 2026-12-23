"""Generate a service-private overlay from the pinned Leo exchange host."""

import ast
from hashlib import sha256
from pathlib import Path
import sys

SOURCE = "bf7a03e4cc01b7291633a434b8e7b45a577467ab91a78fb1ee4ce773c5c68a12"
PROCESS = """
    def process(self) -> None:
        settings = self.config["exchange"]["shared_usdm_margin"]["leo_worker"]
        if (self.state != State.PAUSED or settings.get("orderwise_budget") is not True
                or type(self.strategy).__name__ != "LeoHost" or Trade.get_open_trades()):
            self.exchange.set_entry_routing_active(False)
            raise RuntimeError("unexpected Leo host state")
        from time import monotonic
        if monotonic() >= getattr(self, "_refresh_host", 0):
            self.wallets.update()
            self._refresh_host = monotonic() + 60
        Trade.commit()
        self.exchange.set_entry_routing_active(True)
        # Preserve the conservative exchange reserve while the grid owns HYPE.
        self.exchange.publish_nfi_reserve(
            [], self.wallets.get_available_stake_amount(),
            self.wallets.get_total_stake_amount(), self.config["max_open_trades"])
        self.last_process = datetime.now(UTC)
"""


def build(data, folder):
    if sha256(data).hexdigest() != SOURCE:
        raise ValueError("unexpected release")
    lines = data.decode().splitlines(True)
    (bot,) = [
        n for n in ast.parse(data).body if isinstance(n, ast.ClassDef) and n.name == "FreqtradeBot"
    ]
    (proc,) = [n for n in bot.body if isinstance(n, ast.FunctionDef) and n.name == "process"]
    old = "".join(lines[proc.lineno - 1 : proc.end_lineno])
    for part in ("set_entry_routing_active(True)", "publish_nfi_reserve(", "datetime.now(UTC)"):
        if part not in old:
            raise ValueError(part)
    lines[proc.lineno - 1 : proc.end_lineno] = [PROCESS]
    (i,) = [i for i, s in enumerate(lines) if "StrategyResolver.load_strategy(self.config)" in s]
    pad = lines[i][: len(lines[i]) - len(lines[i].lstrip())]
    lines.insert(
        i,
        pad
        + f'self.config.update(strategy="LeoHost", strategy_path={str(folder)!r}, position_adjustment_enable=False, cancel_open_orders_on_exit=False)\n',
    )
    result = "".join(lines)
    compile(result, "freqtradebot.py", "exec")
    return result


if __name__ == "__main__":
    folder = Path(__file__).resolve().parent / "host"
    code = build(Path(sys.argv[1]).read_bytes(), folder)
    with Path(sys.argv[2]).open("x") as out:
        out.write(code)

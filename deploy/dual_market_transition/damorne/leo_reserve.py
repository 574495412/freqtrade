"""Build a separate Freqtrade module for the paused HYPE host. No service actions."""

import ast
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import sys

SOURCE = "14ee3cbddda2b78fe960dae99ecb51187e35ba4536bbbdb98ae42dad60b5c1a8"
OLD = """        if self.state == State.RUNNING and (
            leo_settings.get("full_grid_budget") or leo_settings.get("orderwise_budget")
        ):"""
NEW = """        # HYPE uses its own admission. Keep publishing after completed paused
        # cycles without enabling NFI entries or bypassing the reserve calculator.
        if (self.state == State.RUNNING and (
            leo_settings.get("full_grid_budget") or leo_settings.get("orderwise_budget")
        )) or (self.state == State.PAUSED and leo_settings.get("orderwise_budget") is True):"""


def build(data):
    if sha256(data).hexdigest() != SOURCE or data.decode().count(OLD) != 1:
        raise ValueError("unexpected Freqtrade runtime")
    result = data.decode().replace(OLD, NEW)
    compile(result, "freqtradebot.py", "exec")
    return result.encode()


def verify(data):
    # Execute the actual entry and reserve blocks separately from network and DB I/O.
    tree = ast.parse(data)
    (process,) = [
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "process"
    ]
    blocks = [
        n
        for n in process.body
        if isinstance(n, ast.If)
        and any(
            isinstance(c, ast.Attribute) and c.attr in {"enter_positions", "publish_nfi_reserve"}
            for c in ast.walk(n)
        )
    ]
    if len(blocks) != 2:
        raise ValueError("unexpected process layout")
    code = compile(ast.Module(body=blocks, type_ignores=[]), "process", "exec")
    states = SimpleNamespace(RUNNING=1, PAUSED=2, STOPPED=3, RELOAD_CONFIG=4)
    for state in range(1, 5):
        for orderwise, full in [(True, False), (False, True), (False, False)]:
            bot = Mock(state=state, config={"max_open_trades": 14})
            bot.get_free_open_trades.return_value = 2
            trade = Mock()
            settings = dict(orderwise_budget=orderwise, full_grid_budget=full)
            exec(code, dict(self=bot, State=states, Trade=trade, leo_settings=settings))
            if bot.enter_positions.call_count != int(state == 1):
                raise ValueError("NFI entry gate changed")
            publish = bot.exchange.publish_nfi_reserve
            expected = state == 1 and (orderwise or full) or state == 2 and orderwise
            if publish.call_count != int(expected):
                raise ValueError("unexpected reserve publication")
            if expected:
                publish.assert_called_once_with(
                    trade.get_open_trades.return_value,
                    bot.wallets.get_available_stake_amount.return_value,
                    bot.wallets.get_total_stake_amount.return_value,
                    14,
                    entry_stake_slots=bot.strategy.entry_stake_slots,
                    remaining_capped_rebuy_margin=bot.strategy.remaining_capped_rebuy_margin,
                )


if __name__ == "__main__":
    result = build(Path(sys.argv[1]).read_bytes())
    verify(result)
    with Path(sys.argv[2]).open("xb") as out:
        out.write(result)
    print("12 state checks passed", sha256(result).hexdigest())

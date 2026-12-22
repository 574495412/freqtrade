"""Validate only the paused pair list overlays with Freqtrade's own env parser."""
import shlex
from pathlib import Path
from freqtrade.configuration.environment_vars import _flat_vars_to_nested_dict

for market, pair in (("spot", "UNI/USDT"), ("futures", "BTC/USDT:USDT")):
    path = Path(__file__).with_name(f"99-damorne-{market}.conf")
    fields = {}
    for line in path.read_text().splitlines()[1:]:
        (assignment,) = shlex.split(line.removeprefix("Environment="))
        key, value = assignment.split("=", 1)
        fields[key] = value
    expected = dict(initial_state="paused", pairlists=[dict(method="StaticPairList")],
                    exchange=dict(pair_whitelist=[pair]))
    if _flat_vars_to_nested_dict(fields, "FREQTRADE__") != expected:
        raise ValueError("paused overlay mismatch")

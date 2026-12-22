"""Read-only capability inventory. Report flags, never credentials or account identifiers."""

from importlib.util import find_spec
from pathlib import Path
from .settings import identity
from ..inspect_both import report
from .native609 import leverage


def main():
    old = report("futures")
    _, path = identity(old["pid"], require_clear=False)
    print("linked ledger", path.is_file(), "dynamic", leverage(0.01), leverage(0.08))
    env = (Path("/proc") / str(old["pid"]) / "environ").read_bytes().split(b"\0")
    prefix = b"FREQTRADE__EXCHANGE__SHARED_USDM_MARGIN__LEO_WORKER__"
    for item in env:
        if item.startswith(prefix):
            name, _, value = item[len(prefix) :].partition(b"=")
            if name in {b"FULL_GRID_BUDGET", b"ORDERWISE_BUDGET", b"ENTRIES_PAUSED"}:
                print(name.decode(), value.lower() == b"true")
            elif b"RESERVE" in name:
                print("reserve field", name.decode())
    for k in ["websockets", "exchange_calendars", "longbridge", "src", "pandas"]:
        print(k, find_spec(k) is not None)
    for kind in ("spot", "futures"):
        data = report(kind)
        print(
            kind,
            "local open trades",
            sum(x[-1] for x in data["open_trades"]),
            "orders",
            data["open_orders"],
        )
    print("same Leo worker", old == report("futures"))


if __name__ == "__main__":
    main()

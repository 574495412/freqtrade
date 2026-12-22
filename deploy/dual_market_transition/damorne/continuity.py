"""Read-only SOXL tape repair through the existing guarded Binance session."""

from decimal import Decimal as D
from .executor import SYMBOL, HOST, millis


def block(rows, first, stop):
    if not isinstance(rows, list) or [r["id"] for r in rows] != list(range(first, stop)):
        raise ValueError("non-contiguous trade block")
    prev = 0
    for r in rows:
        if (
            type(r["time"]) != int
            or not prev <= r["time"] <= millis()
            or type(r["isBuyerMaker"]) != bool
        ):
            raise ValueError("invalid trade clock or side")
        prev = r["time"]
        for k in ("price", "qty"):
            value = D(r[k])
            if not value.is_finite() or value <= 0:
                raise ValueError("invalid trade")
    return rows


def repair(client, first, stop, deadline):
    if client.host != HOST or not 0 < first < stop <= first + 4000:
        raise ValueError("repair scope")
    pages = []
    while first < stop:
        n = min(1000, stop - first)
        if millis() >= deadline:
            raise ValueError("late repair")
        ticket = client.guard.acquire(200, max_wait=1)
        try:
            client.guard.before_transport()
            if millis() >= deadline:
                raise ValueError("late quota")
            result = client.session.get(
                HOST + "/fapi/v1/historicalTrades",
                params=dict(symbol=SYMBOL, fromId=first, limit=n),
                headers={"X-MBX-APIKEY": client.key},
                allow_redirects=False,
                timeout=3,
            )
            at = millis()
            client.guard.response(result.status_code, result.headers, result.text)
            if result.status_code != 200 or at >= deadline:
                raise ValueError("unavailable trade block")
            rows = block(result.json(), first, first + n)
            if pages and pages[-1][0][-1]["time"] > rows[0]["time"]:
                raise ValueError("reversed clock")
            pages.append((rows, at))
            first += n
        finally:
            client.guard.release(ticket)
    return pages


if __name__ == "__main__":
    from .feedback import connect

    with connect("futures") as (client, _):
        pages = repair(client, 571527000, 571528001, millis() + 12000)
        print("read-only historical trades", sum(len(rows) for rows, _ in pages))

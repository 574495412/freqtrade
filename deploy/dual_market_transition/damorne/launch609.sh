#!/bin/sh
# Run as the existing service user. Inherit the worker's Python module path only.
set -eu
umask 077
test "$(id -un)" = freqtrade
root=$(CDPATH='' cd -- "$(dirname "$0")/../.." && pwd -P)
cd /opt/freqtrade
pid=$(systemctl show -p MainPID --value freqtrade-live-futures.service)
test "$pid" -gt 0
v=$(tr '\0' '\n' <"/proc/$pid/environ" | sed -n 's/^PYTHONPATH=//p')
test -n "$v"
export PYTHONPATH="$root:/opt/freqtrade:$v"
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 TZ=UTC
test "$#" = 1
case "$1" in
  --check)
    .venv-paper/bin/python -B -c 'from src.trading.connectors.binance.usdm_margin_reservations import UsdMSharedMarginReservations, UsdMMarginReconciliation, verified_available_usdt, wallet_covers_usdm_fills'
    exec .venv-paper/bin/python -uB -m dual_market_transition.damorne.production609 ;;
  --live-200)
    exec .venv-paper/bin/python -uB -m dual_market_transition.damorne.runner609 --live-200 ;;
  *) exit 2 ;;
esac

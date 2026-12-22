#!/bin/bash
set -eu
here=$(cd "$(dirname "$0")" && pwd)
cd /opt/freqtrade
pid=$(systemctl show -p MainPID --value freqtrade-live-futures)
test "$pid" -gt 1
vars=()
while IFS= read -r -d '' item; do
    case "$item" in
    FREQTRADE__EXCHANGE__SHARED_USDM_MARGIN__LEO_WORKER__JOURNAL=*|FREQTRADE__EXCHANGE__SHARED_USDM_MARGIN__LEO_WORKER__CREDENTIALS=*) vars+=("$item");;
    PYTHONPATH=*) vars+=("PYTHONPATH=/opt/freqtrade:${item#*=}");;
    esac
done < "/proc/$pid/environ"
test "${#vars[@]}" = 3
nsenter -t "$pid" -m -- runuser -u freqtrade -- env "${vars[@]}" OPENBLAS_NUM_THREADS=1 /opt/freqtrade/.venv-paper/bin/python -B "$here/leo_readiness.py"
test "$pid" = "$(systemctl show -p MainPID --value freqtrade-live-futures)"

#!/bin/bash
# Single cutover from the observed Dec 24 flat DAmorne instance. No Leo service writes.
set -euo pipefail
unit=damorne609-live.service
live=/etc/systemd/system/$unit
dir=/opt/damorne-703fa43be/deploy/dual_market_transition/damorne
src=$(cd "$(dirname "$0")" && pwd)
pidofunit() { systemctl show -p MainPID --value "$1"; }
leo() {
    [[ $(pidofunit freqtrade-live-futures) == 261008 ]]
    systemctl is-active --quiet freqtrade-leo-notifications
    [[ $(ls -l /proc/261008/fd | grep -Ec '[.](leo-worker|hype-route)$') == 2 ]]
}
flat() {
    cd /opt/freqtrade
    runuser -u freqtrade -- env PYTHONPATH=/opt/damorne-703fa43be/deploy OPENBLAS_NUM_THREADS=1 .venv-paper/bin/python -B - <<'PY'
import sqlite3
from dual_market_transition.damorne.resume609 import load
def ledger(name):
    db = sqlite3.connect(f"file:/var/lib/damorne609/{name}.sqlite?mode=ro",uri=True)
    db.execute("BEGIN")
    return db
f,s = ledger("futures"),ledger("spot")
if (any(f.execute("select 1 from "+t+" limit 1").fetchone() for t in ("intents","executions","pending_read"))
        or s.execute("select 1 from spot limit 1").fetchone()
        or f.execute("select 1 from decisions where status is not 'complete' limit 1").fetchone()):
    raise RuntimeError("requires separate handover")
cursor,stamp=f.execute("select cursor,stamp from checkpoints where id=1").fetchone()
saved=load(f.execute("select payload,digest from native_checkpoint where id=1").fetchone(),stamp,cursor)
if saved[2] or stamp!=f.execute("select max(t) from decisions").fetchone()[0]:
    raise RuntimeError("pending leg or stale checkpoint")
print("FLAT_CHECKPOINT",stamp)
PY
}
[[ ${1:-} == --preflight || ${1:-} == --switch-live-200 ]] || exit 2
leo
[[ $(pidofunit "$unit") == 261157 && $(systemctl show -p FragmentPath --value "$unit") == "$live" ]]
echo "57ae24914762ef746444e601179b892aafac91642bafa8866e8a8bd5e718c66c  $live" | sha256sum -c -
cmp <(sed s/405383266/703fa43be/g "$live") "$src/$unit"
echo "afe2befc5f12de4fc62a8981748e3a6fec808d1e8a3f88d559ef0c359f810f89  $dir/observer.py" | sha256sum -c -
flat
timeout 55 runuser -u freqtrade -- /bin/sh "$dir/launch609.sh" --check
leo
flat
[[ $1 == --switch-live-200 ]] || exit 0
[[ $(pidofunit "$unit") == 261157 ]]
systemctl stop "$unit"
[[ $(pidofunit "$unit") == 0 && $(systemctl show -p Result --value "$unit") == success ]]
flat
leo
tmp=$(mktemp "$live.XXXXXX")
install -m644 "$src/$unit" "$tmp"
mv -T "$tmp" "$live"
systemctl daemon-reload
leo
systemctl start "$unit"
systemctl is-active "$unit"
leo

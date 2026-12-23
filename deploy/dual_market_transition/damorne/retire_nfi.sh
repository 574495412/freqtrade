#!/bin/bash
# For the pinned Leo release. Keep the two exchange-owned strategies and all ledgers.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd -P)
cd /opt/freqtrade
[[ $here =~ ^/opt/damorne-[0-9a-f]{9}/deploy/dual_market_transition/damorne$ ]]
case ${1:-} in --prepare|--switch-live-200) ;; *) exit 2;; esac
dm=damorne609-live.service
leo=freqtrade-live-futures.service
spot=freqtrade-live-spot.service
sel=freqtrade-live-selector
units=/etc/systemd/system
bot=/opt/freqtrade/user_data/deployment/leo-orderwise-745dd4708/runtime/freqtrade/freqtradebot.py
overlay=$here/leo_host_runtime.py
idof() { systemctl show -p MainPID --value "$1"; }
old() {
    [[ $(idof "$dm") == 262769 && $(idof "$leo") == 261008 && $(idof "$spot") == 245481 ]]
    systemctl is-active --quiet freqtrade-leo-notifications
    if systemctl is-active --quiet "$sel.timer" "$sel.service"; then return 1; fi
    cmp "$units/$dm" "$here/$dm"
    cmp "$bot" "/proc/261008/root$bot"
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
old
flat
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
.venv-paper/bin/python -B "$here/build_host.py" "$bot" "$tmp/host.py"
if [[ -e $overlay ]]; then cmp "$tmp/host.py" "$overlay"; else install -m644 "$tmp/host.py" "$overlay"; fi
grep -F 'set_entry_routing_active(True)' "$overlay"
grep -F 'def publish_nfi_reserve' "$(dirname "$bot")/exchange/binance.py"
sed -e 's/freqtrade-live-spot.service //g' -e "s|/opt/damorne-703fa43be/deploy/dual_market_transition/damorne|$here|g" "$here/$dm" > "$tmp/$dm"
cat > "$tmp/host.conf" <<EOF
[Service]
Environment=LEO_HOST_ONLY=1
ExecStartPre=
ExecStartPre=/usr/bin/cmp $overlay $bot
BindReadOnlyPaths=$overlay:$bot
EOF
printf '[Unit]\nConditionPathExists=/etc/freqtrade/explicit-nfi-reactivation-required\n' > "$tmp/off.conf"
[[ ! -e /etc/freqtrade/explicit-nfi-reactivation-required ]]
for u in "$spot" "$leo" "$sel.service" "$sel.timer";do
    [[ ! -e $units/$u.d/zzz-retire.conf ]]
done
bash "$here/leo_check.sh"
old
flat
echo PREPARED
[[ $1 == --switch-live-200 ]] || exit 0
systemctl stop "$dm"
[[ $(idof "$dm") == 0 && $(systemctl show -p Result --value "$dm") == success ]]
flat
for u in "$spot" "$sel.service" "$sel.timer";do
    install -D -m644 "$tmp/off.conf" "$units/$u.d/zzz-retire.conf"
done
install -D -m644 "$tmp/host.conf" "$units/$leo.d/zzz-retire.conf"
install -m644 "$tmp/$dm" "$units/$dm"
systemctl daemon-reload
systemctl disable --now "$sel.timer" "$spot"
systemctl stop "$sel.service"
[[ $(idof "$spot") == 0 ]]
systemctl restart "$leo"
for i in {1..90};do
    p=$(idof "$leo")
    if [[ $p -gt 1 && $p != 261008 ]] && nsenter -t "$p" -m -- cmp -s "$overlay" "$bot" &&
       [[ $(ls -l "/proc/$p/fd" | grep -Ec '[.](leo-worker|hype-route)$') == 2 ]];then
        bash "$here/leo_check.sh"
        timeout 60 runuser -u freqtrade -- sh "$here/launch609.sh" --check
        systemctl start "$dm"
        systemctl is-active "$dm" "$leo" freqtrade-leo-notifications
        echo RETIRED
        exit 0
    fi
    sleep 2
done
echo HOST_NOT_READY
exit 1

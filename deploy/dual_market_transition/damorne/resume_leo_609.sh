#!/bin/bash
# One-use cutover for the verified Dec 24 deployment. Run only by the account owner.
set -euo pipefail
[[ ${1:-} == --resume-hype-and-live-200 ]] || exit 2
cd /opt/freqtrade
unit=freqtrade-live-futures
dir=/opt/damorne-405383266
helpers=$dir/deploy/dual_market_transition/damorne
mod=/opt/freqtrade/user_data/deployment/leo-orderwise-745dd4708/runtime/freqtrade/freqtradebot.py
out=$dir/leo-paused-f118cdb36.py
backup=$mod.pre-leo-f118cdb36
log=user_data/deployment/mainnet-100-20261109/futures/freqtrade.log
old=14ee3cbddda2b78fe960dae99ecb51187e35ba4536bbbdb98ae42dad60b5c1a8
new=bf7a03e4cc01b7291633a434b8e7b45a577467ab91a78fb1ee4ce773c5c68a12
pidofunit() { systemctl show -p MainPID --value "$1"; }
checkfile() { echo "$1  $2" | sha256sum -c -; }
preflight() {
  [[ $(pidofunit damorne609-live) == 0 && $(pidofunit freqtrade-live-spot) == 245481 ]]
  systemctl is-active --quiet freqtrade-leo-notifications
  timeout 55 runuser -u freqtrade -- /bin/sh "$helpers/launch609.sh" --check
}
[[ $(pidofunit "$unit") == 247347 && ! -e "$backup" && ! -L "$mod" ]]
checkfile "$old" "$mod"
checkfile "$new" "$out"
preflight
bash "$helpers/leo_check.sh" | grep -x 'HYPE_SIGNED_MATCH flat 0'
[[ $(pidofunit "$unit") == 247347 ]]
cp -p "$mod" "$backup"
checkfile "$old" "$backup"
tmp=$(mktemp "$mod.XXXXXX")
install -m644 "$out" "$tmp"
checkfile "$new" "$tmp"
mv -T "$tmp" "$mod"
systemctl restart "$unit"
pid=$(pidofunit "$unit")
[[ $pid -gt 1 && $pid != 247347 ]]
checkfile "$new" "/proc/$pid/root$mod"
for attempt in {1..100}; do
  [[ $(pidofunit "$unit") == "$pid" ]]
  if grep -F "Bot heartbeat. PID=$pid," "$log" | tail -1 | grep -q PAUSED &&
     ls -l "/proc/$pid/fd" | grep '[.]leo-worker$' >/dev/null; then
    break
  fi
  sleep 3
done
grep -F "Bot heartbeat. PID=$pid," "$log" | tail -1 | grep PAUSED
# Signed startup reconciliation accepts flat or an owned, fully covered position.
bash "$helpers/leo_check.sh"
preflight
[[ $(pidofunit "$unit") == "$pid" ]]
[[ $(awk '/MemAvailable/{print $2}' /proc/meminfo) -gt 600000 ]]
systemctl start damorne609-live
systemctl is-active "$unit" damorne609-live

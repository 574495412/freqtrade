# Spot and futures inventory before NFI replacement

This branch contains a read-only preflight. It cannot place orders, disable entries, restart workers or activate a strategy. HOLD remains set even if both ledgers are readable.

On the target, use a separate checkout outside the running worker directory. Verify origin against the operator repository and obtain the full expected revision from the reviewed push. For an existing clean staging checkout on the published branch, run the following commands with EXPECTED_SHA set to that revision.

```sh
set -eu
branch=feature/nfi-dual-market-preflight
test "$(git remote get-url origin)" = https://github.com/574495412/freqtrade.git
test "$(git branch --show-current)" = "$branch"
test -z "$(git status --porcelain)"
test "$(git ls-remote --exit-code origin "refs/heads/$branch" | cut -f1)" = "${EXPECTED_SHA:?}"
git pull --ff-only origin "$branch"
test "$(git rev-parse HEAD)" = "$EXPECTED_SHA"
test -z "$(git status --porcelain)"
python3 -B -m unittest deploy.dual_market_transition.test_both
python3 -B -m deploy.dual_market_transition.inspect_both
```

The inspector checks each systemd PID, worker market and open database inode before querying SQLite. Verify ownership of every open position, regular order and conditional order separately against the venue. A missing receipt means unknown exposure. Preserve existing position managers and shared Leo processes. Keep the combined 200 USDT allocation unassigned until both instruments, their execution adapters and the budget split are validated. SOXLUSDT perpetual signals have no equivalent Binance SOXLUSDT spot pair in the current preflight.

If a check fails, leave the active checkout and both services untouched. No trading rollback is required for this inventory.

# SOXL order adapter

This is a library, with a GET-only deployment probe. Importing the library starts no worker. It never changes margin type, leverage or account mode. There is no BTC or HYPE route. The spot adapter is confined to SOXLBUSDT. Leave existing NFI and Leo processes in place during inventory.

The order mapping and pre-dispatch checks come from the local Vibe-Trading SOXL recover689 work, the receipt ledger from bridge699 and the reconciliation rules from the local Binance usdm_order_recovery module. The deployment copy uses relative imports and omits the SDK demo reader. No research inputs or credentials are distributed.

The single writer must supply fresh native tape events from live signals and a one-way Snapshot reconciled with open SOXL orders. Use a private persistent SQLite path per account. Recover and refresh before each decision and on expiry. A missing venue receipt blocks additional submissions. An unconfirmed cancellation is not a release. A producer must account for all trades already committed during recovery from SQLite, including fills discovered before a timeout. Never submit historical event logs.

The deployment keeps the 200 USDT combined ceiling and withholds 100 USDT for spot. This is an upper bound on opening margin plus estimated fees. It is not a realized loss guarantee or a shared wallet allocator. The caller must reserve remaining_budget and leo_free atomically against all other consumers before dispatch. The production signal process and shared reservations are not installed here. The probe always opens the transport read-only.

Run from a clean staging checkout using Python 3.11 or later.

    python3 -B -m unittest deploy.dual_market_transition.damorne.test_orders deploy.dual_market_transition.damorne.test_executor

Run the absolute path to probe.py with the active Freqtrade interpreter from /opt/freqtrade. It only reads instrument configuration, risk rows, working orders and worker identity.

SOXLBUSDT spot support uses its own API host, ledger, order IDs and account probe (pass spot to probe.py). Map LONG events only, subject to native price limits and the actual spot book. Never borrow or sell unrelated inventory. Use an independent cash allocation and reserve base fees. Only one unresolved order is allowed. An unexpected fee asset or missing execution blocks new instructions. This adapter does not establish strategy profitability or activate either worker.

## Original 609 signal integration

native609.py carries the frozen riskexit609/session_low.py.txt rules (source SHA256 9d15baf6826a2ba6894a9cc98ec5e13f31ded6b200bd034fee73a30827a1d52b). Only the ten feature inputs and research window bounds are externalized. stream609.py retains the mutable books between callbacks. Its inputs come from the Vibe-Trading feature process. The production feed and position manager are not launched by the test command. This version does not apply the later leverage haircut.

The settings command is separate from order dispatch. It permits only flat SOXL isolation or a flat SOXL leverage adjustment. It never changes HYPE or account-wide position mode. Route checks native leverage again before submission. The shared slot reuses the incumbent participant of the existing wallet ledger only after incumbent retirement. The wallet reader must return a fresh signed balance for the same alias. The protected Leo floor is external and mandatory. Only the owned terminal order with complete fills and confirmed wallet state can release a claim. A crash after wallet reservation may leave a blocked slot and requires reconciliation. Never clear claims on a timer.

check.sh runs the adapter tests. runtime.py reads the running workers and ledger identity. Neither starts trading. Feature continuity, live cutover, allocation, signal scheduling and grouped reduction supervision must be verified before routing an order.

The 200 USDT pilot budget reserves 100 for spot and caps futures margin including opening risk at 99, matching the observed incumbent slot. Keep 1 unallocated. Reductions are not risk increases. The existing Leo incumbent reservation is not itself a guarantee of funds for all future HYPE orders. A fresh positive Leo floor, no NFI open risk, explicit retirement and confirmation of unchanged worker identity are required for new SOXL exposure. No changes to Leo configuration or scheduling.

## Binance-only observation

market609.py projects the Vibe feature functions with Binance SOXLB and SOXSB spot bars for the ETF pair and nine USDT perpetual reference legs. MPWR is unknown and contributes both bounds at its original weight. The exchange calendar was exported from exchange_calendars for 2025–2028. Refresh before expiry. No Longbridge access is required. This input change invalidates automatic transfer of the historical return or replication evidence.

observer.py is a finite GET-only diagnostic using a hypothetical flat 99 USDT account. It halts on a signal and never submits it. An incomplete clock fails the run. Signed receipts are checked separately with feedback.py. binding.py reads the existing Leo wallet through the running worker's Vibe module and checks timing after quota admission. A successful balance read does not allocate the protected floor. continuity.py requires the historical market data entitlement and charges 200 weight per page. Never infer a missing print from an aggregated order.

Run python -B -m dual_market_transition.damorne.bridge609 1 from the worker root with the staging deploy directory on PYTHONPATH for a signed, read-only first-intent check. This brackets the finite market run with two independent spot and futures reconciliations. It uses the initial futures cash cap throughout the window. It has no live wallet reservation, no continuous user stream and no order authority. AccountClock.advance separately accepts a reconciled snapshot for one native clock or one batch of simultaneous fills. Cancellation, conflicts and mixed fill times require reconciliation. Never use a cached observation to authorize a trade.

Use bridge609 0 to reconcile a single initial account snapshot without starting public market reads. The observer requests the next 1000 trades on a five-second boundary or after 500 new IDs, and stops if a tape response reaches 75% of the shared weight threshold. Other consumers can still exhaust the shared budget. supervise609.recover_both coordinates owned expiries and reconciliation independently of the signal path. It is a single pass, not an installed timer or live service.

## NFI entry freeze

98-damorne-pause.conf is a systemd service drop-in for freqtrade-live-spot and freqtrade-live-futures. It changes the initial state on next start only. Reloading systemd does not change running bot state. Keep both services alive for owned exits and embedded Leo. Require full_grid_budget off because paused workers do not publish the running NFI reserve. Verify the new worker PID, its initial state, the PAUSED log transition and the independent Leo heartbeat before declaring takeover. The drop-in does not enable DAmorné. Removing this specific drop-in and reloading systemd only restores the previous startup configuration.

## Continuous callbacks and current limits

watch609 PRIVATE_DIRECTORY keeps a read-only SQLite clock log, with an exclusive process lock. It calls the native signal clock with a hypothetical flat 99 USDT account and does not assign funds. It backs off after input failures and starts a new observation window. Do not infer fill or account parity from this log.

production609 without arguments performs a disposable signed GET-only startup check. It needs the same Python module search path as the running futures worker in addition to the release deploy directory. The two latest NFI states must be PAUSED, the Leo and HYPE file locks held and the incumbent ledgers clear except for UNI. Never log the credentials or the worker environment.

runner609.run_account uses a single account owner and a blocking market callback. The production binding requires explicit write authorization, one private persistent directory and the shared Leo ledger. Restarts require fully reconciled orders and no interrupted decision. Each completed decision atomically records its fill cursor, an execution-only JSON snapshot and the native module digest. After a reader exception the owner cancels opening orders, preserves unexpired reductions, services expiry during backoff and rechecks account ownership before restoring on fresh input. With outstanding risk the resumed cycle permits reductions only until reconciled flat. It does not replay missed market clocks. On unconfirmed fills, stale clocks or feed failure, the loop fails closed to new decisions. It does not flatten open risk, recover an interrupted write or guarantee cancellation deadlines during delayed exchange responses. Shutdown attempts to cancel journaled opening orders on both venues. Unexpired reductions remain in place. The spot leg uses confirmed LONG fill deltas on dispatch and on subsequent unchanged clocks within the original order window. It can miss fills after expiry or replacement. It does not chase an expired trade. Unmatched spot inventory blocks new risk and needs reconciliation. Do not enable funded routing while these limitations and the observed tape gaps remain unresolved.

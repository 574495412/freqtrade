# SOXL order adapter

This is a library, with a GET-only deployment probe. Importing the library starts no worker. It never changes margin type, leverage or account mode. There is no BTC or HYPE route. Leave existing NFI and Leo processes in place during inventory.

The order mapping and pre-dispatch checks come from the local Vibe-Trading SOXL recover689 work, the receipt ledger from bridge699 and the reconciliation rules from the local Binance usdm_order_recovery module. The deployment copy uses relative imports and omits the SDK demo reader. No research inputs or credentials are distributed.

The single writer must supply fresh native tape events from live signals and a one-way Snapshot reconciled with open SOXL orders. Use a private persistent SQLite path per account. Recover and refresh before each decision and on expiry. A missing venue receipt blocks additional submissions. An unconfirmed cancellation is not a release. A producer must account for all trades already committed during recovery from SQLite, including fills discovered before a timeout. Never submit historical event logs.

The deployment keeps the 200 USDT combined ceiling and withholds 100 USDT for spot. This is an upper bound on opening margin plus estimated fees. It is not a realized loss guarantee or a shared wallet allocator. The caller must reserve remaining_budget and leo_free atomically against all other consumers before dispatch. The production signal process and shared reservations are not installed here. The probe always opens the transport read-only.

Run from a clean staging checkout using Python 3.11 or later.

    python3 -B -m unittest deploy.dual_market_transition.damorne.test_orders deploy.dual_market_transition.damorne.test_executor

Run the absolute path to probe.py with the active Freqtrade interpreter from /opt/freqtrade. It only reads instrument configuration, risk rows, working orders and worker identity.

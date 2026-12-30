# Account reconciliation after a reset

Keep new entries paused if the exchange and the local ledger disagree. A timeout can leave an accepted order working at the exchange. Check its status and any partial fills before attempting another order.

## Before any reset review

1. Confirm the exchange environment and the account that was reset.
2. Compare balances, open orders, recent fills and fees with local positions and pending order records. Include manually held coins.
3. Preserve the ledger and a backup. Leave unresolved orders and positions intact while investigating differences.

## Binance Spot Demo

Use the Demo reset review in Overview only after confirming a deliberate exchange reset. The review checks the exchange account, open orders, local positions and pending requests. If the checks succeed, it records a new baseline and leaves entries paused.

Read the result before resuming. If any check fails, investigate the discrepancy without deleting the database or clearing the halt by hand.

## Spot Testnet

Testnet has no automatic reset-and-resume workflow. The recovery helper preserves trading state and records evidence. Reconcile the exchange account and durable records before resuming entries.

## What the dashboard can confirm

The worker checks balances and orders periodically, so external changes can take a cycle to appear. A healthy web process does not establish that holdings match or that trading can safely resume.

See [order reconciliation](../app/bot_engine.py) and [local storage](../app/state_store.py) for the implementation.

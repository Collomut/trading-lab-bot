# V1 adversarial audit and local validation

## Order execution

V1 already derived an order ID from the symbol, side and trading decision, and wrote an intent before submitting. The recovery gap was that an order lookup returning no result could retire an intent whose submission might have reached Binance. Binance documents that a matching-engine timeout can leave the execution status unknown. The updated Demo execution paths persist a dispatch claim before sending, keep an unconfirmed send unresolved, and require affirmative zero-fill evidence before submitting a replacement maker quote. Reconciliation and dispatch check the same parent order lock, so recovery cannot retire an intent just claimed by a worker. [Binance Spot REST API](https://developers.binance.com/en/docs/products/spot/rest-api)

The intent, first dispatch row and initial audit event commit together. Order status updates also commit with their audit entry. Both SQLite and PostgreSQL retain an unresolved attempt through restart. PostgreSQL imports dispatch records when the SQLite snapshot includes them and uses a consistent snapshot when exporting them for incident investigation. Legacy attempts with insufficient evidence require review. The earlier report of a modified Live desk source file could not be reproduced. Its indexed and normalized worktree content matched.

## Dashboard

The dashboard stores a hash of each browser session in its state database. Sessions survive process restarts, expire after 30 minutes of inactivity or 12 hours total, and are revoked by logout or credential rotation. Browser writes require a session-bound CSRF token in both a cookie and a header. The Demo and Live workspaces both use the protected sign-out action.

## Historical strategy screen

The fixed-rule screen used Binance Spot hourly archives for eight symbols and evaluated January 2025 through October 2026. Decisions used closed bars and trades filled at the next bar open. This screen capped allocation at three positions and 20% aggregate exposure at each rebalance. The reported profit factor uses completed position episodes and includes the simulated costs. [Binance Public Data](https://github.com/binance/binance-public-data)

| Candidate | Completed round trips | Net return at 25 bps per side | Net profit factor at 25 bps per side | Annualized net Sharpe |
| --- | ---: | ---: | ---: | ---: |
| Four-hour momentum | 1,165 | −8.28% | 0.70 | −1.81 |
| Daily momentum | 227 | +1.16% | 1.11 | 0.26 |
| Daily momentum with variance-ratio filter | 28 | +0.04% | 1.02 | 0.03 |
| Audit minimum | 150 independent trades | — | 1.45 | 1.20 |

The three candidates had 99, 23 and 16 non-overlapping trade clusters, respectively. This is a conservative proxy for independence. The archive had already been inspected during previous research, and the number of historical parameter trials could not be established. The results are an exploratory screen without a valid deflated-Sharpe test. The profit-factor and Sharpe failures are sufficient to reject all three for promotion. The harness has no order-routing code.

Run the screen with the project’s normalized Binance hourly CSV archive.

```powershell
python -m research.backtest_audit_momentum --data <archive-directory>
```

## Open release gates

- Binance user-data streaming, event deduplication, partial-fill reconstruction and symbol-level suspension remain open. Binance currently documents signed WebSocket subscriptions for Spot user data. The cumulative quantity from successive fill reports needs to be checked for monotonicity, with unique individual fills used for fee attribution. [Binance Spot WebSocket API](https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/ws-api/user-data-stream)
- The Live desk still needs fresh spread and depth checks, ATR-based protection, and verified order and cancellation handling before any automated protection-gap response. A triggered stop-limit order can remain unfilled.
- Audit records need a hash chain with an independently stored checkpoint to detect deletion of its latest records. The order journal’s transactional audit entries address write consistency.
- The local forced-exit test covers six dispatch boundaries with a simulated venue. Demo verification against Binance remains outstanding. The checkout has no authorization to deploy this audit candidate or to place exchange orders. The active strategy and the three-position limit in the candidate are preserved.

# Trading Lab

Trading Lab tracks crypto spot trades from the first signal to the final fee. It shows which orders filled, why others were skipped and how much each closed trade earned or lost.

[Wide Swings](app/wide_swings.py) runs on Binance Spot Demo. The [paper simulator](app/paper_lab.py) compares it with Trial over the same hours. Consistent profitability after fees remains unproven.

## Wide Swings in action

![BTC/USDT hourly chart on the Trading Lab dashboard](docs/market.webp)

On 30 December 2026 at 11:00 Kigali time (09:00 UTC), [Wide Swings checked eight markets](docs/signals.webp). All eight were waiting for the next eligible funding settlement.

The price chart and signal cards come from a local run using public Binance data. The chart shows Bitcoin’s price change.

## Demo trade history and analytics

Captured from the running Binance Spot Demo dashboard on 30 December 2026. The latest recorded close was 19 December. The table shows the eight most recent closes. Analytics covers all 32 closed trades across the account.

| [Trade history](docs/demo-history.webp) | [Analytics](docs/demo-analytics.webp) |
| --- | --- |
| [![Eight recent Demo closes with dates, pairs and reconciliation status](docs/demo-history.webp)](docs/demo-history.webp) | [![Demo win rate, profit factor and cumulative results after fees](docs/demo-analytics.webp)](docs/demo-analytics.webp) |

The account won 24 of 32 trades. Losses outweighed gains after fees, giving a profit factor of 0.48. The screenshots omit balances, dollar amounts, exact times and order details.

## Run the tests

Use Python 3.11 in a fresh virtual environment. The tests run without exchange credentials.

```sh
python -m pip install -r requirements.txt
python tests.py
```

To test the optional manual desk upgrade, run `python tests/check_live_migration.py`
with the PostgreSQL server tools on your path. This creates a temporary database
with no network listener. It never connects to your configured database.
The [upgrade](migrations/002_live_journal.sql) is separate from Demo startup.
Verify a backup and rehearse on an isolated copy before applying it.

Analytics groups verified sales by entry route. A manual exit can close a bot
position, so this grouping alone cannot measure an unattended strategy.
The seven-day execution panel counts automated buy requests, including partial
fills. New Demo orders record the best bid, ask and quantities when available.
The cancellation timer measures the local delay after a reply. It cannot
establish queue position or guarantee a fill at the displayed price.

## Open the Demo dashboard

Copy [`.env.example`](.env.example) to `.env`. Set your Demo keys and a private dashboard token. Keep live keys blank and new entries paused. The separate [manual desk](app/live_manual.py) can place real orders with live credentials and confirmation.

```sh
python app/dashboard.py
```

Startup can contact Binance and reconcile positions. Check balances and open orders in the [local dashboard](http://127.0.0.1:5000) before enabling entries.

[Research](research/README.md) · [Reset recovery](docs/testnet_reset_recovery.md) · [Railway](.railway/README.md)

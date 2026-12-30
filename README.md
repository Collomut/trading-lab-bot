# Trading Lab

Trading Lab tracks crypto spot trades from the first signal to the final fee. It shows which orders filled, why others were skipped and how much each closed trade earned or lost.

[Wide Swings](app/wide_swings.py) runs on Binance Spot Demo. The [paper simulator](app/paper_lab.py) compares it with Trial over the same hours. Consistent profitability after fees remains unproven.

![Analytics showing fees, closed trades and cumulative profit using sample data](docs/analytics.webp)

Both this chart and the [open positions preview](docs/positions.webp) use fictional trades to illustrate the dashboard.

## Run the tests

Use Python 3.11 in a fresh virtual environment. The tests run without exchange credentials.

```sh
python -m pip install -r requirements.txt
python tests.py
```

## Open the Demo dashboard

Copy [`.env.example`](.env.example) to `.env`. Set your Demo keys and a private dashboard token. Keep live keys blank and new entries paused. The separate [manual desk](app/live_manual.py) can place real orders with live credentials and confirmation.

```sh
python app/dashboard.py
```

Startup can contact Binance and reconcile positions. Check balances and open orders in the [local dashboard](http://127.0.0.1:5000) before enabling entries.

[Research](research/README.md) · [Reset recovery](docs/testnet_reset_recovery.md) · [Railway](.railway/README.md)

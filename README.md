# Trading Lab

Python crypto market research and paper-trading bot.

> **Automated bot execution stays paper/Testnet only.** A separate operator-confirmed Live Spot desk is available only after its own restricted API credentials and account checks pass. The automated strategy has not demonstrated a profitable edge; backtests are research, not a forecast.

## Run locally

1. Install dependencies: `python -m pip install -r requirements.txt`
2. Copy `.env.example` to `.env` and add keys for the selected Binance paper environment (`PAPER_ENVIRONMENT=demo` or `testnet`). Keep secrets out of GitHub and chat.
3. Start with a paper/Testnet check:

```bash
python tests.py
python main.py --once
```

To open the dashboard on this computer, run `python dashboard.py` and visit
`http://127.0.0.1:5000`. Local mode binds to loopback by default, so other
devices on the network cannot open it. Keep `DASHBOARD_HOST=127.0.0.1` in
`.env`; Railway sets a public bind host through its platform environment.

`--once` runs one strategy cycle and may place Demo orders. The default `macro_donchian_ema72` profile is the EMA72/Donchian candidate (7-day breakout above EMA480 with an entry-only ATR14 ceiling of 2.5% of price, exit on a completed 1-hour close below EMA72) with a prior-5-bar swing stop floored at 4% and a distant 100×ATR backstop target. It had the strongest historical profit factor among reviewed candidates, but it remains unvalidated research, not a proven profitable edge, and live orders stay disabled. The optional `dynamic_regime` profile adds a three-closed-bar regime gate. Its stable-downtrend RSI recovery experiment is entry-disabled by default because it lost across historical slices; the separate opt-in flag is for controlled Demo evidence collection, not a validated opportunity. The default watchlist is BTC, ETH, and SOL against USDT. Broader watchlists and alternate entries did not show a robust improvement in recent holdout/stress checks, so enabling them solely to force more trades is not justified. Open positions retain their original exit policy. The generic `--backtest` replay does not model this profile. Continuous paper trading with `--interval 60` may place Demo orders.

## Railway

- Deploy from the `testnet-prelaunch-safeguards` branch. To auto-deploy on push, connect the GitHub repository `Collomut/trading-lab-bot` (project → Settings → Source → GitHub) and set that branch as the deploy branch. Pushing to it then triggers a Railpack rebuild and deploy automatically.
- Keep one replica and mount a Volume at `/app/data` with `DATA_DIR=/app/data`.
- Set different long random secrets for `DASHBOARD_TOKEN` and `DASHBOARD_VIEWER_TOKEN`. The admin token has full dashboard access, including Demo and Live. The viewer token stays read-only and cannot open Live pages or call Live APIs. For per-person viewer logs, give each person a distinct `DASHBOARD_VIEWER_TOKEN_<NAME>` variable instead of sharing one viewer token. Sign-ins use a non-persistent, HttpOnly, SameSite=Strict session cookie with a 30-minute idle and 12-hour absolute server-side expiry; HTTPS uses Secure and the `__Host-` cookie prefix. Access logs record role, access label, session reference, IP, browser, page/action, and result, but never tokens or request bodies. A shared token identifies a session/device, not a person's legal identity. Keep tokens, exchange keys, and `DATABASE_URL` in Railway variables (never in the repo). Required exchange variables are `API_KEY`/`API_SECRET` for the selected paper environment, or `DEMO_API_KEY`/`DEMO_API_SECRET` when using Binance Demo keys.
- Keep `PAPER_TRADING=true` and select `PAPER_ENVIRONMENT=demo` or `testnet` for the automated bot. That bot remains separate from Live manual trading.
- For a personal lab, run the dashboard locally and create a dedicated Binance Spot API key restricted to the lab's current public IP. If the ISP changes that IP, update Binance's allowlist before reconnecting; the desk fails closed while the IP does not match. Unrestricted keys are blocked. Enable reading and Spot trading only; disable withdrawals, margin borrowing, futures, and internal/universal transfers. Put `LIVE_API_KEY` and `LIVE_API_SECRET` in the local `.env` file, never in GitHub or chat. The desk remains locked unless Binance permissions, fresh account values/prices, no unknown orders, and risk limits pass. Defaults: 5% of account value and 10% of free USDT per buy, 15% total exposure, 3 open markets, and a 2% daily buy pause. The stop is optional; without it, the full investment is at risk.
- Startup runs `start.py`, which completes the guarded SQLite-to-Postgres migration check before replacing itself with the dashboard/worker; a migration error prevents startup.
- Account or order reconciliation failures halt trading. Process-monitored exits also depend on the worker and network staying online.
- Railway uses the repository's Railpack configuration with Infrastructure as
  Code in `.railway/railway.ts` (the deprecated `railway.json` was removed).
  The Procfile and Dockerfile share the same Python startup entrypoint.
- The GitHub Actions workflow compiles the Python sources and runs the deterministic test suite on every push and pull request.

## Operating boundaries

- The default `macro_donchian_ema72` profile is a guarded Demo/Testnet research candidate, not a validated profitable strategy. The optional `dynamic_regime` profile routes stable uptrends to EMA72/Donchian and otherwise stands aside; its stable-downtrend RSI recovery experiment replayed net-negative (PF < 1) in most historical slices and is therefore disabled by default (paper opt-in via `ENABLE_DOWNTREND_RECOVERY_TESTNET=true`).
- The EMA72/Donchian candidate was positive in strategy-only historical slices but breached the training drawdown screen and quickly reached existing loss halts. No range or high-volatility strategy passed the cost-adjusted screen, so those regimes are deliberately not traded.
- `python main.py --once` can place paper orders in the configured Demo or Testnet account. Do not use it as a read-only health check.
- `python main.py --backtest` is an exploratory replay for legacy strategies; it does not simulate the EMA72 candidate or dynamic routing. Use dedicated research scripts and documented historical data for candidate evaluation.
- SQLite remains the default local store. Setting `DATABASE_URL` enables the guarded Postgres/Supabase store and import check.
- Live manual orders, order intents, account checks, and activity use separate `live_manual_*` records. No bot signal or Demo order handler sends a Live order.

## Project notes

- [Current pre-launch review](docs/audits/pre-launch-readiness.md)
- [Strategy research](research/README.md)
- [Testnet limits](docs/testnet_limits.md) and [reset recovery](docs/testnet_reset_recovery.md)
- [Historical audits](docs/audits/archive/)
- [Configuration example](.env.example)

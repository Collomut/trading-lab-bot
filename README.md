# Trading Lab

Trading Lab follows a spot trade from the first market signal to the final fee. We use it to test whether a crypto strategy can still earn a profit when orders arrive late, fill only in part or miss altogether.

The dashboard separates Binance Spot Demo orders from simulated trades. It records why a trade was skipped, what filled, how much was paid in fees and how far the account fell from its peak.

**Research status** · Wide Swings is the lead Demo strategy. It has yet to demonstrate consistent profitability after costs. All automated trading is restricted to paper environments. A separate [manual trading desk](live_manual.py) can place real spot orders with live credentials and operator confirmation.

## How it works

| Stage | What the system does |
| --- | --- |
| [Signal](wide_swings.py) | Checks eight spot markets for the first hourly rebound after unusually negative funding. Funding is a market indicator. Orders are spot purchases. |
| [Risk](risk_manager.py) | Checks position limits, available funds, drawdown and trading pauses before committing capital. |
| [Execution](bot_engine.py) | Tracks orders, partial fills, fees and protective exits. Unresolved account differences can pause new entries. |
| [Experiments](paper_lab.py) | Compares Wide Swings and Trial over matching periods and shows how costs, delays and missed orders affect the result. |

## Run the tests

Use Python 3.11 in a clean virtual environment. The tests use fixtures and require no exchange credentials.

```sh
python -m pip install -r requirements.txt
python -m unittest discover
```

## Run the Demo dashboard

Copy [`.env.example`](.env.example) to `.env`. Supply Binance Demo credentials and a private dashboard token. Leave live credentials blank. The example starts with new entries paused.

```sh
python dashboard.py
```

Open [the local dashboard](http://127.0.0.1:5000). Confirm the environment and account balances before enabling entries. Dashboard startup can contact Binance and reconcile existing positions.

## Further reading

- [How to interpret the research](research/README.md)
- [Account reconciliation and reset recovery](docs/testnet_reset_recovery.md)
- [Railway service configuration](.railway/README.md)

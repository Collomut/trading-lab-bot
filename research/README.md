# How to read the research

An order can miss even when a chart shows a price that would have been profitable. Trading Lab separates three kinds of evidence.

| Evidence | What it tells us |
| --- | --- |
| Recorded Demo orders | Whether the exchange accepted, filled or cancelled an order and what fees it reported. |
| Matched replays | How candidate strategies compare when they start at the same time with the same balance, manual holdings and risk limits. |
| Historical simulations | How sensitive a result is to costs, prices and delays. Candles cannot tell us our place in an order queue. |

## What we measure

Compare closed profit after fees, the value of open positions, completed trade count and the largest decline from a previous account peak. Check individual trades too. A candidate can report more profit simply because a new position blocked a later losing trade.

A strategy change needs to earn more after fees, preserve trades and avoid deeper drawdown under delayed and worse fills. Repeated tests on the same dates are exploratory. Prospective observations are still needed.

## Where the evidence lives

The current dashboard uses [Demo records](../demo_replay.py) and the [paper comparison engine](../paper_lab.py). The scripts in this folder support earlier strategy studies and regression tests. Running the legacy backtest does not reproduce the current Wide Swings account.

The [historical studies](https://github.com/Collomut/trading-lab-bot/tree/ca35123d0942d77889be7ed3b90934c9b32971c2/research) retain earlier strategy reviews, scripts and [saved results](https://github.com/Collomut/trading-lab-bot/tree/ca35123d0942d77889be7ed3b90934c9b32971c2/research/results). Older source comments refer to files in that snapshot. The [engineering audits](https://github.com/Collomut/trading-lab-bot/tree/ca35123d0942d77889be7ed3b90934c9b32971c2/docs/audits) document findings at the time of each review. They do not certify the current release.

Keep downloaded data, generated results and private account records outside version control.

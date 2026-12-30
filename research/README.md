# Evaluating a strategy

Compare [Demo order records](../app/demo_replay.py) and [paper results](../app/paper_lab.py) from the same starting time, balance, manual holdings and risk limits. Include fees, partial fills, missed orders and the value of open positions.

A candidate needs to earn more after fees, preserve trade count and avoid deeper drawdowns even with delays and worse prices. Reusing dates makes a test exploratory. Candles alone cannot establish whether an order would have filled.

The two scripts here support regression tests for earlier strategies. They cannot reproduce the current Wide Swings account. See the [archived studies and results](https://github.com/Collomut/trading-lab-bot/tree/ca35123d0942d77889be7ed3b90934c9b32971c2/research) for older scripts referenced in the code.

Keep market downloads, generated results and account records out of Git.

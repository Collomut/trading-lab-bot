# V1 capital-preservation audit

Audit of deployed V1 commit ef2383d, December 8, 2026. The current Railway
configuration uses Binance Spot Demo, eight USDT markets, and hourly candles.
The account had two tracked open positions, clean exchange reconciliation, and
no unresolved order intents when inspected. The desired thresholds are maximum
drawdown below 8%, profit factor above 1.4, and annualized Sharpe above 1.5.

| Handover module | V1 implementation | Gaps and upgrade path |
| --- | --- | --- |
| A. Regime and no-trade filter | Regime router uses ADX14, EMA200, three stable confirmations, hourly data validation, a fixed volatility ceiling, and a spread gate before orders. | Add a causal 4-hour trend regime, hourly ATR percentile bands, and a 5 bps maximum spread for the candidate. Keep Spot in cash when range, transition or downtrend rules block entries. |
| B. Multi-confirmation entry | Active uptrend route uses EMA72/Donchian. A previous EMA pullback route exists and has negative reviewed evidence. | Register one fixed research candidate using an EMA200/EMA50 bias, RSI or Keltner pullback, and volume plus MACD or engulfing confirmation. Apply the target-to-cost rule before sizing or submitting an entry. |
| C. Stop, sizing and exits | Position sizing caps planned equity risk and notional. There are symbol precision and minimum-notional checks, native stop handling, and legacy break-even/trailing policies. | Candidate uses a 1.75 ATR stop, 0.5% planned risk, a 2.25R cost-adjusted target, fee-aware break-even at 1R and ATR trailing after 1.5R. Existing positions retain their recorded exit policy. |
| D. Portfolio protection | State persists in SQLite/Postgres. V1 has UTC-day and peak equity checks, route-scoped loss halts, sizing caps, and position correlation checks. | Candidate measures rolling 24-hour marked equity and persists its pause and flatten intent. Per the follow-up instruction, it retains V1's three-position maximum with 20% gross Spot exposure and a four-hour cooldown after three closed losses. |
| E. Execution and security | Demo/Spot route uses client IDs, persistent intents, reconciles at startup and in each cycle, and places an exchange-side stop. REST pacing, rotating logs, and alerts already exist. | Add bounded retry behavior for read-only requests that honors provider cooldown. A dual native stop/target bracket needs venue-specific order-list confirmation and reconciliation of both legs. Preserve the existing verified stop and app-managed exit lifecycle during this change. |
| Validation | Existing tests cover order lifecycle and storage. The evaluated incumbent had limited historical edge and a net-negative recent Demo sample. | Replay the fixed candidate across the 2022, 2023 and 2024–2026 periods at normal and adverse costs. Treat reviewed historical bars as chronological evaluation. Fresh forward evidence is a separate promotion dependency. |

## Venue decisions

V1 trades Spot Demo. Its supported native protection uses a Spot stop order.
A second independent sell order can compete for the same reserved inventory.
A Binance Spot OCO order list is the appropriate native bracket design, and
its lifecycle must be reconciled before it can replace supported protection.
Futures trigger and reduce-only flags belong to a separate execution product.
[Binance Spot trading endpoints](https://developers.binance.com/docs/binance-spot-api-docs/rest-api/trading-endpoints)

An order timeout or 5xx may leave its execution status unknown. Retrying an
ambiguous submission can duplicate a fill. Preserve the persisted client ID
and order lookup path. For reads, respect Retry-After on 429 and stop requests
when Binance responds with an IP ban warning. [Binance REST behavior](https://developers.binance.com/en/docs/products/spot/rest-api)

The app can validate configuration and keep keys server-side. Verifying
withdrawal permission and key restrictions requires an authorized Binance
account-side inspection. Historical OHLCV does not contain historical
bid/ask quotes, order depth, or queue position. Record the spread assumption
when replaying a spread-gated candidate.

## Replay result and release decision

The fixed candidate finished below zero after modeled costs in each of five
separate calendar windows and in the continuous portfolio replay. The continuous
portfolio reached the existing 5% peak lock in 2022 and stayed locked. The
annual windows restart flat to show behavior under other conditions. These
windows cover different market regimes, while the data has been used in earlier
project research. They cannot serve as a fresh forward test.

The base case charges 10 bps in fees and 5 bps of slippage per side, plus
half of a 5 bps full spread on each side. The stress case charges 20 bps in fees
and 10 bps of slippage per side with the same spread. The runner uses a next-open
entry, stop-first handling, a conservative exit at the first available open
after an archive gap, and a new indicator warmup after a missing candle. Stop
moves use the completed close for the next bar. Sharpe uses UTC daily equity
returns with zero risk-free rate, annualized over 365 days.

| 2026 review on 10,000 USDT | Trades | Net USDT | Win rate | Profit factor | Max drawdown | Sharpe |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Base | 40 | -228.35 | 20.00% | 0.747 | 4.023% | -0.781 |
| Adverse costs | 41 | -247.14 | 24.39% | 0.746 | 4.287% | -0.751 |
| Base with current public Spot filters | 40 | -225.52 | 20.00% | 0.750 | 3.999% | -0.771 |
| Adverse costs with current public Spot filters | 41 | -244.77 | 21.95% | 0.748 | 4.268% | -0.744 |

The candidate remains in research. The optional filters apply present-day
public Spot rules as a sensitivity test. Venue-native triggers can still fail
to fill at the modeled price. The three-position and 20% exposure caps, round-trip
risk estimate and 5 bps spread cap are integrated in the existing V1 automatic
entry path in this worktree. Its existing order identity, reconciliation and
stop lifecycle govern any position. The candidate's rolling halt, timed
cooldown, and new staged exits run in the isolated study. The incumbent keeps
its existing UTC-day and operator-reviewed loss halts.

## Repeat the checks

The archive must contain the eight SYMBOLUSDT_1h.csv files, each with
timestamp_ms, open, high, low, close, and volume columns, from October 1, 2021
through December 4, 2026 UTC.

    python -m pytest -q tests.py research/test_capital_preservation.py
    python -m research.backtest_capital_preservation --data-dir PATH_TO_BINANCE_CSV --output research/results/capital_preservation_2026_12_08.json

Add this option to check the saved public Binance Spot filters as well.

    --spot-filters research/results/binance_spot_filters_2026_12_08.json

Exchange acceptance and recovery of both native OCO legs remain a separate Demo
verification item. Verify the account's key restrictions on the Binance side
before any review for real-money permissions.

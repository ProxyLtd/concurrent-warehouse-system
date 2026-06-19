# Alpaca Multi-Strategy Trading Bot

A Python trading bot that connects to the [Alpaca Markets](https://alpaca.markets)
API and trades five instruments simultaneously with three independent strategies,
unified ATR-based risk management, and CSV trade/P&L logging.

> **Educational scaffold.** Defaults to Alpaca **paper trading**. Trading
> involves real financial risk. Review and test thoroughly before pointing this
> at a live account. Nothing here is financial advice.

## Instruments & strategies

| Strategy | Instruments | Timeframe | Logic |
|----------|-------------|-----------|-------|
| **Mean Reversion** | SPY, QQQ | 15-min | 20-period SMA +/- std dev. Long when price is >=1.5 sigma (SPY) / 1.8 sigma (QQQ) below the mean, short when that far above. Exit on return to the mean. |
| **Momentum Breakout** | BTC/USD | 1-hour | 20-period Donchian channel. Long on breakout above the high / short on breakdown below the low, each needing volume >=1.5x the 20-period average. 2x ATR trailing stop. |
| **Trend Following** | GLD, USO | 4-hour | 50/200 EMA crossover. Long on golden cross, short on death cross. 3x ATR trailing stop. |

## Risk management (every strategy, no exceptions)

- **ATR-based sizing.** Position size = `(equity x 1%) / ATR(14)`, so a 1-ATR
  adverse move equals exactly 1% of account equity. Quiet instruments get larger
  positions, volatile ones smaller - dollar risk per trade stays constant.
- **Hard stop.** Placed exactly 1 ATR from entry = 1% of equity. Always on.
- **Trailing stops.** 2x ATR (breakout) and 3x ATR (trend), ratcheting one way only.
- **Correlation filter.** If SPY *and* QQQ are both long, new BTC/USD longs are
  blocked to avoid doubling up on risk-on exposure.

## Project structure

```
config.py                       # all parameters + credentials loading
.env / .env.example             # API keys (never commit real keys)
requirements.txt
bot/
  main.py                       # continuous loop + scheduler
  backtest.py                   # 6-month historical replay + metrics + chart
  portfolio.py                  # Alpaca client, orders, positions, CSV logging
  risk_manager.py               # ATR sizing, stops, correlation filter
  strategies/
    base.py                     # Signal type + indicator helpers (SMA/EMA/ATR)
    mean_reversion.py
    momentum_breakout.py
    trend_following.py
```

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env            # then edit .env with your Alpaca paper keys
python -m bot.main
```

## Output

- **trades.csv** - `timestamp, instrument, direction, entry_price, exit_price, pnl, position_size, strategy`
- **daily_pnl.csv** - `date, equity, realized_pnl_today`
- **bot.log** - runtime log

## How it runs

`bot/main.py` runs a continuous loop. Each strategy group is polled at its own
cadence (15 min / 1 h / 4 h); the loop ticks every 30 s and only re-evaluates a
group when it's due. Equities are evaluated only while the market clock is open;
crypto trades 24/7. API and connection errors are retried with exponential
backoff, and any unexpected error is logged without killing the loop.

## Backtesting

Before risking anything, validate the logic over history:

```bash
python -m bot.backtest
```

This pulls ~6 months of bars for all five instruments at their native
timeframes, replays each strategy through the **same** strategy + risk-manager
code the live bot uses (0.05% slippage per fill, $0 commission), and reports per
instrument and for the combined portfolio (correlation filter on):

- total trades, win rate, average win, average loss, profit factor
- maximum drawdown, Sharpe ratio, total return

It prints a summary table, **flags any strategy with a negative Sharpe or a
maximum drawdown over 15%**, and saves an equity-curve chart to
`backtest_results.png`. Do not go live until the flagged strategies are
addressed (loosen/tighten entry thresholds, ATR multiples, or EMA/channel
periods in `config.py` and re-run).

## Notes & limitations

- Uses the `alpaca-trade-api` library as requested (now in maintenance; new
  projects may prefer `alpaca-py`).
- Equity shorting requires a margin account and a shortable/borrowable symbol.
- Position state is tracked in memory and reconciled against the broker each tick;
  restarting the bot re-syncs open positions but loses in-flight trailing-stop
  levels (they re-initialize from current price/ATR).
- The backtester (`bot/backtest.py`) is a bar-close replay: it fills at the
  bar's close (or stop level) plus slippage and does not model intrabar order
  queueing or partial fills. Treat its numbers as indicative, not exact.

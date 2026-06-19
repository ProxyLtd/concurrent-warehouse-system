"""
Central configuration for the Alpaca multi-strategy trading bot.

All secrets are read from a .env file (see .env.example). Everything else
- instrument universe, per-strategy parameters, risk limits, polling cadence -
lives here so the behaviour of the bot can be tuned in one place.
"""

import os

from dotenv import load_dotenv

load_dotenv()

# --------------------------------------------------------------------------- #
# Alpaca credentials / endpoints
# --------------------------------------------------------------------------- #
ALPACA_API_KEY = os.getenv("ALPACA_API_KEY", "")
ALPACA_SECRET_KEY = os.getenv("ALPACA_SECRET_KEY", "")

# Paper trading by default. Set ALPACA_BASE_URL to the live endpoint only when
# you genuinely intend to trade real money.
ALPACA_BASE_URL = os.getenv("ALPACA_BASE_URL", "https://paper-api.alpaca.markets")

# Data feed: "iex" is available on free accounts, "sip" needs a subscription.
ALPACA_DATA_FEED = os.getenv("ALPACA_DATA_FEED", "iex")

# --------------------------------------------------------------------------- #
# Instrument universe
# --------------------------------------------------------------------------- #
# Alpaca uses "BTC/USD" for crypto symbols. The equities are plain tickers.
EQUITY_SYMBOLS = ["SPY", "QQQ", "GLD", "USO"]
CRYPTO_SYMBOLS = ["BTC/USD"]
ALL_SYMBOLS = EQUITY_SYMBOLS + CRYPTO_SYMBOLS


def is_crypto(symbol: str) -> bool:
    """Crypto symbols trade 24/7 and use the '/' separator on Alpaca."""
    return "/" in symbol


# --------------------------------------------------------------------------- #
# Risk management (applies to every strategy, no exceptions)
# --------------------------------------------------------------------------- #
# Fraction of total account equity risked per trade. A 1-ATR adverse move and
# the hard stop are both pinned to this number, so risk per trade is constant
# regardless of how volatile the instrument is.
RISK_PER_TRADE = 0.01            # 1% of equity
ATR_PERIOD = 14                  # 14-period ATR for sizing + stops

# Hard stop distance, expressed as a fraction of equity. This is identical to
# RISK_PER_TRADE by design: the position is sized so 1 ATR == 1% of equity, and
# the stop sits exactly 1 ATR away.
HARD_STOP_EQUITY_FRACTION = 0.01

# --------------------------------------------------------------------------- #
# Strategy 1 - Mean Reversion (SPY, QQQ)
# --------------------------------------------------------------------------- #
MEAN_REVERSION = {
    "symbols": ["SPY", "QQQ"],
    "timeframe": "15Min",
    "lookback": 20,              # SMA / std-dev window
    # Per-symbol entry thresholds in standard deviations.
    "entry_std": {"SPY": 1.5, "QQQ": 1.8},
    "poll_seconds": 15 * 60,     # re-evaluate every 15 minutes
    "bars_to_fetch": 100,
}

# --------------------------------------------------------------------------- #
# Strategy 2 - Momentum Breakout (BTC/USD)
# --------------------------------------------------------------------------- #
MOMENTUM_BREAKOUT = {
    "symbols": ["BTC/USD"],
    "timeframe": "1Hour",
    "channel_period": 20,        # 20-period high / low channel
    "volume_period": 20,         # 20-period average volume
    "volume_multiple": 1.5,      # breakout needs >= 1.5x average volume
    "trailing_atr_mult": 2.0,    # trailing stop = 2 x ATR
    "poll_seconds": 60 * 60,     # re-evaluate every hour
    "bars_to_fetch": 100,
}

# --------------------------------------------------------------------------- #
# Strategy 3 - Trend Following (GLD, USO)
# --------------------------------------------------------------------------- #
TREND_FOLLOWING = {
    "symbols": ["GLD", "USO"],
    "timeframe": "4Hour",
    "fast_ema": 50,
    "slow_ema": 200,
    "trailing_atr_mult": 3.0,    # trailing stop = 3 x ATR
    "poll_seconds": 4 * 60 * 60,  # re-evaluate every 4 hours
    "bars_to_fetch": 300,        # need >= 200 for the slow EMA
}

# --------------------------------------------------------------------------- #
# Correlation filter
# --------------------------------------------------------------------------- #
# If both SPY and QQQ are already long, block new BTC/USD longs to avoid
# doubling up on risk-on exposure.
CORRELATION_FILTER = {
    "risk_on_longs": ["SPY", "QQQ"],
    "blocked_symbol": "BTC/USD",
    "blocked_direction": "long",
}

# --------------------------------------------------------------------------- #
# Bookkeeping / runtime
# --------------------------------------------------------------------------- #
TRADES_CSV = os.getenv("TRADES_CSV", "trades.csv")
DAILY_PNL_CSV = os.getenv("DAILY_PNL_CSV", "daily_pnl.csv")
LOG_FILE = os.getenv("LOG_FILE", "bot.log")

# Main loop tick. The scheduler inside main.py decides which strategies are due
# on each tick based on their poll_seconds.
MAIN_LOOP_SECONDS = 30

# How long to back off after an API error before retrying (seconds).
API_RETRY_BACKOFF = [2, 4, 8, 16]

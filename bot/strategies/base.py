"""Shared building blocks for the strategy modules.

`Signal` is the common contract every strategy emits. The indicator helpers
(SMA / EMA / standard deviation / ATR) are kept here so the three strategies and
the risk manager all compute the same numbers the same way.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

import pandas as pd


# Canonical action vocabulary used across the whole bot.
ENTER_LONG = "enter_long"
ENTER_SHORT = "enter_short"
EXIT = "exit"


@dataclass
class Signal:
    """A desired action emitted by a strategy.

    The strategy decides *what* it wants to do and *why*; it does not know about
    position size or account equity. The risk manager turns an entry signal into
    a concrete order quantity and stop price.
    """

    symbol: str
    action: str                       # ENTER_LONG / ENTER_SHORT / EXIT
    strategy: str                     # human-readable strategy name
    price: float                      # reference price at signal time (last close)
    reason: str = ""                  # short explanation for the trade log
    meta: dict = field(default_factory=dict)

    @property
    def is_entry(self) -> bool:
        return self.action in (ENTER_LONG, ENTER_SHORT)

    @property
    def direction(self) -> Optional[str]:
        if self.action == ENTER_LONG:
            return "long"
        if self.action == ENTER_SHORT:
            return "short"
        return None


# --------------------------------------------------------------------------- #
# Indicator helpers
# --------------------------------------------------------------------------- #
def sma(series: pd.Series, period: int) -> pd.Series:
    return series.rolling(window=period, min_periods=period).mean()


def rolling_std(series: pd.Series, period: int) -> pd.Series:
    # Sample standard deviation (ddof=1) - standard for Bollinger-style bands.
    return series.rolling(window=period, min_periods=period).std(ddof=1)


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False, min_periods=period).mean()


def atr(df: pd.DataFrame, period: int) -> pd.Series:
    """Average True Range using Wilder's smoothing.

    Expects columns: high, low, close.
    """
    high = df["high"]
    low = df["low"]
    prev_close = df["close"].shift(1)

    true_range = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)

    # Wilder's smoothing == EMA with alpha = 1/period.
    return true_range.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def enough_bars(df: Optional[pd.DataFrame], needed: int) -> bool:
    return df is not None and not df.empty and len(df) >= needed

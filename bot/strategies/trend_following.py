"""Strategy 3 - Trend Following for GLD and USO.

4-hour candles. Compute 50- and 200-period EMAs. A golden cross (50 EMA crossing
above the 200 EMA) goes long; a death cross (50 EMA crossing below the 200 EMA)
exits the long and opens a short. A 3x ATR trailing stop manages the open
position (enforced by the portfolio layer).
"""

from __future__ import annotations

from typing import Optional

import pandas as pd

from .base import ENTER_LONG, ENTER_SHORT, EXIT, Signal, atr, ema, enough_bars


class TrendFollowingStrategy:
    name = "trend_following"

    def __init__(
        self,
        fast_ema: int,
        slow_ema: int,
        trailing_atr_mult: float,
        atr_period: int,
    ):
        self.fast_ema = fast_ema
        self.slow_ema = slow_ema
        self.trailing_atr_mult = trailing_atr_mult
        self.atr_period = atr_period

    def generate_signal(
        self, symbol: str, df: pd.DataFrame, has_position: bool, position_side: Optional[str]
    ) -> Optional[Signal]:
        if not enough_bars(df, self.slow_ema + 2):
            return None

        close = df["close"]
        fast = ema(close, self.fast_ema)
        slow = ema(close, self.slow_ema)
        atr_series = atr(df, self.atr_period)

        fast_now, fast_prev = float(fast.iloc[-1]), float(fast.iloc[-2])
        slow_now, slow_prev = float(slow.iloc[-1]), float(slow.iloc[-2])
        last_close = float(close.iloc[-1])
        last_atr = float(atr_series.iloc[-1])

        if any(pd.isna(x) for x in (fast_prev, slow_prev, last_atr)):
            return None

        golden_cross = fast_prev <= slow_prev and fast_now > slow_now
        death_cross = fast_prev >= slow_prev and fast_now < slow_now

        meta = {"atr": last_atr, "trailing_atr_mult": self.trailing_atr_mult}

        # --- Manage existing position ---------------------------------------
        if has_position:
            if position_side == "long" and death_cross:
                # Exit the long; emit short to flip in one step.
                return Signal(
                    symbol, ENTER_SHORT, self.name, last_close,
                    reason="death cross (50 EMA below 200 EMA) - flip to short",
                    meta=meta,
                )
            if position_side == "short" and golden_cross:
                return Signal(
                    symbol, ENTER_LONG, self.name, last_close,
                    reason="golden cross (50 EMA above 200 EMA) - flip to long",
                    meta=meta,
                )
            return None

        # --- New entries -----------------------------------------------------
        if golden_cross:
            return Signal(
                symbol, ENTER_LONG, self.name, last_close,
                reason="golden cross (50 EMA above 200 EMA)",
                meta=meta,
            )
        if death_cross:
            return Signal(
                symbol, ENTER_SHORT, self.name, last_close,
                reason="death cross (50 EMA below 200 EMA)",
                meta=meta,
            )
        return None

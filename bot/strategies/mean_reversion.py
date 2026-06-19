"""Strategy 1 - Mean Reversion for SPY and QQQ.

15-minute candles. Compute a 20-period SMA and rolling standard deviation.
Enter long when price is more than `entry_std` deviations below the mean and
short when it is that far above. The thresholds differ per symbol (1.5 for SPY,
1.8 for QQQ). Exit when price crosses back to the moving average.
"""

from __future__ import annotations

from typing import Optional

import pandas as pd

from .base import ENTER_LONG, ENTER_SHORT, EXIT, Signal, enough_bars, rolling_std, sma


class MeanReversionStrategy:
    name = "mean_reversion"

    def __init__(self, lookback: int, entry_std: dict):
        self.lookback = lookback
        self.entry_std = entry_std

    def generate_signal(
        self, symbol: str, df: pd.DataFrame, has_position: bool, position_side: Optional[str]
    ) -> Optional[Signal]:
        if not enough_bars(df, self.lookback + 1):
            return None

        close = df["close"]
        mean = sma(close, self.lookback)
        std = rolling_std(close, self.lookback)

        last_close = float(close.iloc[-1])
        last_mean = float(mean.iloc[-1])
        last_std = float(std.iloc[-1])
        prev_close = float(close.iloc[-2])
        prev_mean = float(mean.iloc[-2])

        if last_std == 0 or pd.isna(last_std) or pd.isna(last_mean):
            return None

        threshold = self.entry_std.get(symbol, 1.5)
        z = (last_close - last_mean) / last_std

        # --- Exit logic: price has reverted to the mean. ---------------------
        if has_position:
            crossed_up = prev_close < prev_mean and last_close >= last_mean
            crossed_down = prev_close > prev_mean and last_close <= last_mean
            if position_side == "long" and crossed_up:
                return Signal(
                    symbol, EXIT, self.name, last_close,
                    reason=f"reverted to mean (z={z:.2f})",
                )
            if position_side == "short" and crossed_down:
                return Signal(
                    symbol, EXIT, self.name, last_close,
                    reason=f"reverted to mean (z={z:.2f})",
                )
            # Already in a position and target not hit - hold.
            return None

        # --- Entry logic: stretched away from the mean. ---------------------
        if z <= -threshold:
            return Signal(
                symbol, ENTER_LONG, self.name, last_close,
                reason=f"{z:.2f} std below mean (<= -{threshold})",
                meta={"z": z, "mean": last_mean, "std": last_std},
            )
        if z >= threshold:
            return Signal(
                symbol, ENTER_SHORT, self.name, last_close,
                reason=f"{z:.2f} std above mean (>= {threshold})",
                meta={"z": z, "mean": last_mean, "std": last_std},
            )
        return None

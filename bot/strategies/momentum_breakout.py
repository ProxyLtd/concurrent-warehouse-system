"""Strategy 2 - Momentum Breakout for BTC/USD.

1-hour candles. Track the 20-period high and low (Donchian channel, computed on
bars *prior* to the current one so the current bar's own extreme can't count as
the breakout level). A close above the prior 20-period high with volume >= 1.5x
the 20-period average volume goes long; a close below the prior 20-period low
with the same volume confirmation goes short / exits a long. A 2x ATR trailing
stop manages the open position (enforced by the portfolio layer).
"""

from __future__ import annotations

from typing import Optional

import pandas as pd

from .base import ENTER_LONG, ENTER_SHORT, EXIT, Signal, atr, enough_bars


class MomentumBreakoutStrategy:
    name = "momentum_breakout"

    def __init__(
        self,
        channel_period: int,
        volume_period: int,
        volume_multiple: float,
        trailing_atr_mult: float,
        atr_period: int,
    ):
        self.channel_period = channel_period
        self.volume_period = volume_period
        self.volume_multiple = volume_multiple
        self.trailing_atr_mult = trailing_atr_mult
        self.atr_period = atr_period

    def generate_signal(
        self, symbol: str, df: pd.DataFrame, has_position: bool, position_side: Optional[str]
    ) -> Optional[Signal]:
        needed = max(self.channel_period, self.volume_period, self.atr_period) + 2
        if not enough_bars(df, needed):
            return None

        # Channel built from bars before the current one (shift(1)).
        prior_high = df["high"].shift(1).rolling(self.channel_period).max()
        prior_low = df["low"].shift(1).rolling(self.channel_period).min()
        avg_vol = df["volume"].shift(1).rolling(self.volume_period).mean()
        atr_series = atr(df, self.atr_period)

        last_close = float(df["close"].iloc[-1])
        last_vol = float(df["volume"].iloc[-1])
        hi = float(prior_high.iloc[-1])
        lo = float(prior_low.iloc[-1])
        vol_ma = float(avg_vol.iloc[-1])
        last_atr = float(atr_series.iloc[-1])

        if any(pd.isna(x) for x in (hi, lo, vol_ma, last_atr)) or vol_ma == 0:
            return None

        volume_ok = last_vol >= self.volume_multiple * vol_ma

        broke_up = last_close > hi
        broke_down = last_close < lo

        # --- Manage existing position ---------------------------------------
        if has_position:
            # Opposite breakout closes the trade. The ATR trailing stop is also
            # checked continuously by the portfolio layer; this is the
            # signal-driven exit.
            if position_side == "long" and broke_down and volume_ok:
                return Signal(
                    symbol, EXIT, self.name, last_close,
                    reason=f"broke 20-period low {lo:.2f} on volume",
                )
            if position_side == "short" and broke_up and volume_ok:
                return Signal(
                    symbol, EXIT, self.name, last_close,
                    reason=f"broke 20-period high {hi:.2f} on volume",
                )
            return None

        # --- New entries -----------------------------------------------------
        if broke_up and volume_ok:
            return Signal(
                symbol, ENTER_LONG, self.name, last_close,
                reason=f"breakout above {hi:.2f}, vol {last_vol:.0f} >= {self.volume_multiple}x avg",
                meta={"atr": last_atr, "trailing_atr_mult": self.trailing_atr_mult},
            )
        if broke_down and volume_ok:
            return Signal(
                symbol, ENTER_SHORT, self.name, last_close,
                reason=f"breakdown below {lo:.2f}, vol {last_vol:.0f} >= {self.volume_multiple}x avg",
                meta={"atr": last_atr, "trailing_atr_mult": self.trailing_atr_mult},
            )
        return None

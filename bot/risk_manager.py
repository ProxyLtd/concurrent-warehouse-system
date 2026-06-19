"""Risk management: ATR-based position sizing, hard stops, correlation filter.

The core rule is identical for every strategy:

    Size each position so that a 1-ATR adverse move equals exactly RISK_PER_TRADE
    (1%) of total account equity.

That gives:

    risk_dollars = equity * RISK_PER_TRADE
    qty          = risk_dollars / ATR          (ATR is in price units)

A quiet (low-ATR) instrument therefore gets a *larger* position and a volatile
(high-ATR) instrument a *smaller* one, so the dollar risk per trade is constant.

The hard stop is placed exactly 1 ATR from entry, which - because of the sizing
above - is precisely 1% of equity. No trade is ever sized or stopped outside
this rule.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Dict, Optional

import config
from bot.strategies.base import atr

logger = logging.getLogger(__name__)


@dataclass
class SizedOrder:
    symbol: str
    direction: str          # "long" or "short"
    qty: float
    entry_price: float
    stop_price: float
    atr: float
    risk_dollars: float
    strategy: str
    reason: str


class RiskManager:
    def __init__(self, atr_period: int = config.ATR_PERIOD,
                 risk_per_trade: float = config.RISK_PER_TRADE):
        self.atr_period = atr_period
        self.risk_per_trade = risk_per_trade

    # ------------------------------------------------------------------ #
    # Position sizing
    # ------------------------------------------------------------------ #
    def compute_atr(self, df) -> Optional[float]:
        if df is None or len(df) < self.atr_period + 1:
            return None
        value = atr(df, self.atr_period).iloc[-1]
        if value is None or value != value or value <= 0:  # NaN or non-positive
            return None
        return float(value)

    def size_position(
        self,
        symbol: str,
        direction: str,
        entry_price: float,
        equity: float,
        atr_value: float,
        allow_fractional: bool,
        strategy: str,
        reason: str,
    ) -> Optional[SizedOrder]:
        """Turn an entry intent into a concrete, risk-controlled order.

        Returns None if the trade cannot be sized sensibly (zero ATR, zero
        equity, or a quantity that rounds to nothing).
        """
        if equity <= 0 or atr_value <= 0 or entry_price <= 0:
            return None

        risk_dollars = equity * self.risk_per_trade
        qty = risk_dollars / atr_value

        if not allow_fractional:
            qty = float(int(qty))  # whole shares only for equities

        if qty <= 0:
            logger.info(
                "Skipping %s: sized qty rounds to 0 (risk $%.2f / ATR %.4f)",
                symbol, risk_dollars, atr_value,
            )
            return None

        # Stop sits exactly 1 ATR away == 1% of equity given the sizing above.
        if direction == "long":
            stop_price = entry_price - atr_value
        else:
            stop_price = entry_price + atr_value

        return SizedOrder(
            symbol=symbol,
            direction=direction,
            qty=qty,
            entry_price=entry_price,
            stop_price=stop_price,
            atr=atr_value,
            risk_dollars=risk_dollars,
            strategy=strategy,
            reason=reason,
        )

    # ------------------------------------------------------------------ #
    # Correlation filter
    # ------------------------------------------------------------------ #
    def passes_correlation_filter(
        self, symbol: str, direction: str, open_positions: Dict[str, str]
    ) -> bool:
        """Block doubling up on risk-on exposure.

        If SPY and QQQ are both already long, refuse new BTC/USD longs.
        `open_positions` maps symbol -> side ("long"/"short").
        """
        cfg = config.CORRELATION_FILTER
        if symbol != cfg["blocked_symbol"] or direction != cfg["blocked_direction"]:
            return True

        risk_on = cfg["risk_on_longs"]
        all_long = all(open_positions.get(s) == "long" for s in risk_on)
        if all_long:
            logger.info(
                "Correlation filter: %s and %s both long - blocking new %s %s",
                *risk_on, symbol, direction,
            )
            return False
        return True

    # ------------------------------------------------------------------ #
    # Trailing stop maintenance
    # ------------------------------------------------------------------ #
    @staticmethod
    def update_trailing_stop(
        direction: str,
        current_price: float,
        atr_value: float,
        atr_mult: float,
        existing_stop: Optional[float],
    ) -> float:
        """Ratchet an ATR trailing stop in the favourable direction only."""
        if direction == "long":
            candidate = current_price - atr_mult * atr_value
            return candidate if existing_stop is None else max(existing_stop, candidate)
        else:
            candidate = current_price + atr_mult * atr_value
            return candidate if existing_stop is None else min(existing_stop, candidate)

    @staticmethod
    def stop_hit(direction: str, current_price: float, stop_price: float) -> bool:
        if direction == "long":
            return current_price <= stop_price
        return current_price >= stop_price

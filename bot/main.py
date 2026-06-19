"""Entry point: the continuous trading loop.

Wires the three strategies to their instruments, polls each at its own cadence
(15m / 1h / 4h), routes signals through the risk manager (ATR sizing, hard stop,
correlation filter) and the portfolio (orders, trailing stops, CSV logging).

Run with:  python -m bot.main
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Dict

import config
from bot.portfolio import Portfolio
from bot.risk_manager import RiskManager
from bot.strategies.base import ENTER_LONG, ENTER_SHORT, EXIT
from bot.strategies.mean_reversion import MeanReversionStrategy
from bot.strategies.momentum_breakout import MomentumBreakoutStrategy
from bot.strategies.trend_following import TrendFollowingStrategy

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler(config.LOG_FILE)],
)
logger = logging.getLogger("bot")


class StrategyGroup:
    """Pairs a strategy instance with its config and a poll timer."""

    def __init__(self, strategy, cfg):
        self.strategy = strategy
        self.cfg = cfg
        self.symbols = cfg["symbols"]
        self.poll_seconds = cfg["poll_seconds"]
        self.last_run = 0.0

    def is_due(self, now: float) -> bool:
        return (now - self.last_run) >= self.poll_seconds


class TradingBot:
    def __init__(self):
        self.portfolio = Portfolio()
        self.risk = RiskManager()
        self.groups = [
            StrategyGroup(
                MeanReversionStrategy(
                    lookback=config.MEAN_REVERSION["lookback"],
                    entry_std=config.MEAN_REVERSION["entry_std"],
                ),
                config.MEAN_REVERSION,
            ),
            StrategyGroup(
                MomentumBreakoutStrategy(
                    channel_period=config.MOMENTUM_BREAKOUT["channel_period"],
                    volume_period=config.MOMENTUM_BREAKOUT["volume_period"],
                    volume_multiple=config.MOMENTUM_BREAKOUT["volume_multiple"],
                    trailing_atr_mult=config.MOMENTUM_BREAKOUT["trailing_atr_mult"],
                    atr_period=config.ATR_PERIOD,
                ),
                config.MOMENTUM_BREAKOUT,
            ),
            StrategyGroup(
                TrendFollowingStrategy(
                    fast_ema=config.TREND_FOLLOWING["fast_ema"],
                    slow_ema=config.TREND_FOLLOWING["slow_ema"],
                    trailing_atr_mult=config.TREND_FOLLOWING["trailing_atr_mult"],
                    atr_period=config.ATR_PERIOD,
                ),
                config.TREND_FOLLOWING,
            ),
        ]
        self._realized_today = 0.0
        self._pnl_log_date = datetime.now(timezone.utc).date()

    # ------------------------------------------------------------------ #
    # Per-symbol evaluation
    # ------------------------------------------------------------------ #
    def evaluate_symbol(self, group: StrategyGroup, symbol: str, positions: Dict[str, str]):
        if not self.portfolio.can_trade(symbol):
            logger.debug("Market closed for %s; skipping", symbol)
            return

        df = self.portfolio.get_bars(symbol, group.cfg["timeframe"], group.cfg["bars_to_fetch"])
        if df is None or df.empty:
            logger.warning("No bars for %s; skipping this cycle", symbol)
            return

        side = positions.get(symbol)
        has_position = side is not None

        # 1) Maintain ATR trailing stops for open breakout/trend positions.
        if has_position:
            self._maintain_trailing_stop(symbol, df)
            # The stop check above may have closed the position.
            if symbol not in self.portfolio.open_positions:
                positions.pop(symbol, None)
                has_position = False
                side = None

        # 2) Ask the strategy what it wants to do.
        signal = group.strategy.generate_signal(symbol, df, has_position, side)
        if signal is None:
            return

        self._handle_signal(signal, positions)

    def _maintain_trailing_stop(self, symbol: str, df):
        pos = self.portfolio.open_positions.get(symbol)
        if pos is None or pos.trailing_atr_mult is None:
            # Mean-reversion positions use only the fixed 1-ATR hard stop.
            self._check_hard_stop(symbol, df)
            return

        atr_value = self.risk.compute_atr(df)
        price = float(df["close"].iloc[-1])
        if atr_value is None:
            return

        new_stop = self.risk.update_trailing_stop(
            pos.direction, price, atr_value, pos.trailing_atr_mult, pos.stop_price
        )
        self.portfolio.set_trailing_stop(symbol, new_stop)

        if self.risk.stop_hit(pos.direction, price, new_stop):
            logger.info("Trailing stop hit for %s at %.4f (stop %.4f)", symbol, price, new_stop)
            self.portfolio.close_trade(symbol, price, reason="trailing stop")

    def _check_hard_stop(self, symbol: str, df):
        pos = self.portfolio.open_positions.get(symbol)
        if pos is None:
            return
        price = float(df["close"].iloc[-1])
        if self.risk.stop_hit(pos.direction, price, pos.stop_price):
            logger.info("Hard stop hit for %s at %.4f (stop %.4f)", symbol, price, pos.stop_price)
            self.portfolio.close_trade(symbol, price, reason="hard stop")

    # ------------------------------------------------------------------ #
    # Signal handling
    # ------------------------------------------------------------------ #
    def _handle_signal(self, signal, positions: Dict[str, str]):
        symbol = signal.symbol
        current_side = positions.get(symbol)

        if signal.action == EXIT:
            if current_side is not None:
                if self.portfolio.close_trade(symbol, signal.price, reason=signal.reason):
                    positions.pop(symbol, None)
            return

        if signal.action in (ENTER_LONG, ENTER_SHORT):
            direction = signal.direction

            # Already positioned the same way -> nothing to do.
            if current_side == direction:
                return

            # Opposite position open -> flip: close first, then re-enter.
            if current_side is not None and current_side != direction:
                if self.portfolio.close_trade(symbol, signal.price, reason="flip: " + signal.reason):
                    positions.pop(symbol, None)
                else:
                    return  # couldn't close; don't stack a new position

            # Correlation filter (e.g. block BTC long if SPY & QQQ both long).
            if not self.risk.passes_correlation_filter(symbol, direction, positions):
                return

            self._open_position(signal, direction, positions)

    def _open_position(self, signal, direction: str, positions: Dict[str, str]):
        symbol = signal.symbol
        try:
            equity = self.portfolio.get_equity()
        except Exception:
            logger.exception("Could not read equity; skipping entry for %s", symbol)
            return

        # ATR for sizing: prefer the value the strategy already computed.
        atr_value = signal.meta.get("atr")
        if atr_value is None:
            df = self.portfolio.get_bars(
                symbol, self._timeframe_for(symbol), config.ATR_PERIOD * 3
            )
            atr_value = self.risk.compute_atr(df)
        if atr_value is None:
            logger.warning("No ATR for %s; skipping entry", symbol)
            return

        order = self.risk.size_position(
            symbol=symbol,
            direction=direction,
            entry_price=signal.price,
            equity=equity,
            atr_value=atr_value,
            allow_fractional=config.is_crypto(symbol),
            strategy=signal.strategy,
            reason=signal.reason,
        )
        if order is None:
            return

        trailing_mult = signal.meta.get("trailing_atr_mult")
        if self.portfolio.open_trade(order, trailing_atr_mult=trailing_mult):
            positions[symbol] = direction

    def _timeframe_for(self, symbol: str) -> str:
        for group in self.groups:
            if symbol in group.symbols:
                return group.cfg["timeframe"]
        return "1Hour"

    # ------------------------------------------------------------------ #
    # Daily P&L bookkeeping
    # ------------------------------------------------------------------ #
    def _maybe_log_daily_pnl(self):
        today = datetime.now(timezone.utc).date()
        if today != self._pnl_log_date:
            self.portfolio.log_daily_pnl(self._realized_today)
            logger.info("Logged daily P&L for %s: %.2f", self._pnl_log_date, self._realized_today)
            self._realized_today = 0.0
            self._pnl_log_date = today

    # ------------------------------------------------------------------ #
    # Main loop
    # ------------------------------------------------------------------ #
    def run(self):
        logger.info("Trading bot starting. Universe: %s", ", ".join(config.ALL_SYMBOLS))
        logger.info("Endpoint: %s (feed=%s)", config.ALPACA_BASE_URL, config.ALPACA_DATA_FEED)

        while True:
            try:
                now = time.monotonic()
                positions = self.portfolio.sync_positions()

                for group in self.groups:
                    if not group.is_due(now):
                        continue
                    group.last_run = now
                    for symbol in group.symbols:
                        try:
                            self.evaluate_symbol(group, symbol, positions)
                        except Exception:
                            logger.exception("Error evaluating %s", symbol)

                self._maybe_log_daily_pnl()

            except KeyboardInterrupt:
                logger.info("Shutdown requested; exiting loop.")
                break
            except Exception:
                # Never let an unexpected error kill the loop.
                logger.exception("Unexpected error in main loop; continuing")

            time.sleep(config.MAIN_LOOP_SECONDS)


def main():
    if not config.ALPACA_API_KEY or not config.ALPACA_SECRET_KEY:
        raise SystemExit(
            "Missing Alpaca credentials. Copy .env.example to .env and fill in "
            "ALPACA_API_KEY / ALPACA_SECRET_KEY."
        )
    TradingBot().run()


if __name__ == "__main__":
    main()

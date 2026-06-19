"""Portfolio / broker layer.

Wraps the Alpaca REST client and owns everything stateful:
  * fetching OHLCV bars (equities and crypto),
  * account equity and market-clock checks,
  * submitting and closing orders,
  * tracking open positions and their ATR trailing stops in memory,
  * writing trades.csv and daily_pnl.csv.

Strategies and the risk manager stay pure; this module is where the side effects
live, and where API errors are caught and retried.
"""

from __future__ import annotations

import csv
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Optional

import pandas as pd

import config

logger = logging.getLogger(__name__)

try:  # alpaca-trade-api is the required dependency; import lazily-friendly.
    import alpaca_trade_api as tradeapi
    from alpaca_trade_api.rest import APIError, TimeFrame, TimeFrameUnit
except ImportError:  # pragma: no cover - surfaced clearly at runtime
    tradeapi = None
    APIError = Exception
    TimeFrame = None
    TimeFrameUnit = None


@dataclass
class OpenPosition:
    symbol: str
    direction: str            # "long" / "short"
    qty: float
    entry_price: float
    strategy: str
    atr: float
    stop_price: float          # hard stop (1 ATR) or trailing stop, whichever applies
    trailing_atr_mult: Optional[float] = None
    opened_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


def _parse_timeframe(tf: str):
    """Convert a config string like '15Min' / '1Hour' / '4Hour' to a TimeFrame."""
    mapping = {
        "15Min": TimeFrame(15, TimeFrameUnit.Minute),
        "1Hour": TimeFrame.Hour,
        "1Min": TimeFrame.Minute,
        "4Hour": TimeFrame(4, TimeFrameUnit.Hour),
        "1Day": TimeFrame.Day,
    }
    if tf not in mapping:
        raise ValueError(f"Unsupported timeframe: {tf}")
    return mapping[tf]


def _normalize(symbol: str) -> str:
    """Alpaca position symbols drop the slash (BTC/USD -> BTCUSD)."""
    return symbol.replace("/", "")


class Portfolio:
    def __init__(self):
        if tradeapi is None:
            raise RuntimeError(
                "alpaca-trade-api is not installed. Run: pip install -r requirements.txt"
            )
        self.api = tradeapi.REST(
            key_id=config.ALPACA_API_KEY,
            secret_key=config.ALPACA_SECRET_KEY,
            base_url=config.ALPACA_BASE_URL,
        )
        # In-memory record of positions this bot opened, keyed by display symbol.
        self.open_positions: Dict[str, OpenPosition] = {}
        self._ensure_csv_headers()

    # ------------------------------------------------------------------ #
    # Generic retry wrapper for transient API/network failures
    # ------------------------------------------------------------------ #
    def _with_retry(self, fn, *args, **kwargs):
        last_exc = None
        for attempt, backoff in enumerate([0] + config.API_RETRY_BACKOFF):
            if backoff:
                time.sleep(backoff)
            try:
                return fn(*args, **kwargs)
            except APIError as exc:
                # A genuine API rejection (e.g. invalid order) shouldn't be
                # retried blindly, but transient 5xx/connection issues should.
                last_exc = exc
                logger.warning("API error (attempt %d): %s", attempt + 1, exc)
            except Exception as exc:  # network / connection resets
                last_exc = exc
                logger.warning("Connection error (attempt %d): %s", attempt + 1, exc)
        logger.error("Giving up after retries: %s", last_exc)
        raise last_exc

    # ------------------------------------------------------------------ #
    # Account / market state
    # ------------------------------------------------------------------ #
    def get_equity(self) -> float:
        account = self._with_retry(self.api.get_account)
        return float(account.equity)

    def is_market_open(self) -> bool:
        clock = self._with_retry(self.api.get_clock)
        return bool(clock.is_open)

    def can_trade(self, symbol: str) -> bool:
        """Crypto trades 24/7; equities only when the market clock is open."""
        if config.is_crypto(symbol):
            return True
        return self.is_market_open()

    # ------------------------------------------------------------------ #
    # Market data
    # ------------------------------------------------------------------ #
    def get_bars(self, symbol: str, timeframe: str, limit: int) -> Optional[pd.DataFrame]:
        tf = _parse_timeframe(timeframe)
        try:
            if config.is_crypto(symbol):
                bars = self._with_retry(
                    self.api.get_crypto_bars, symbol, tf, limit=limit
                )
            else:
                bars = self._with_retry(
                    self.api.get_bars, symbol, tf, limit=limit, feed=config.ALPACA_DATA_FEED
                )
        except Exception:
            logger.exception("Failed to fetch bars for %s", symbol)
            return None

        df = bars.df
        if df is None or df.empty:
            return None
        # Multi-symbol frames carry a 'symbol' column; keep just this symbol.
        if "symbol" in df.columns:
            df = df[df["symbol"] == symbol]
        keep = [c for c in ("open", "high", "low", "close", "volume") if c in df.columns]
        return df[keep].copy()

    # ------------------------------------------------------------------ #
    # Position bookkeeping
    # ------------------------------------------------------------------ #
    def sync_positions(self) -> Dict[str, str]:
        """Return a {display_symbol: side} map from the broker's live positions.

        Reconciles our in-memory view with reality (e.g. a stop that filled
        while we were asleep) by dropping positions the broker no longer holds.
        """
        try:
            live = self._with_retry(self.api.list_positions)
        except Exception:
            logger.exception("Could not list positions; using cached view")
            return {s: p.direction for s, p in self.open_positions.items()}

        live_sides: Dict[str, str] = {}
        live_norm = {_normalize(p.symbol): p for p in live}
        for display_symbol in config.ALL_SYMBOLS:
            p = live_norm.get(_normalize(display_symbol))
            if p is not None:
                live_sides[display_symbol] = p.side  # 'long' / 'short'

        # Drop cached positions the broker no longer reports.
        for sym in list(self.open_positions):
            if sym not in live_sides:
                logger.info("Position %s closed externally; clearing local state", sym)
                self.open_positions.pop(sym, None)
        return live_sides

    def get_current_price(self, symbol: str) -> Optional[float]:
        try:
            if config.is_crypto(symbol):
                quote = self._with_retry(self.api.get_latest_crypto_quote, symbol)
                return float((quote.ap + quote.bp) / 2) if quote.ap and quote.bp else float(quote.ap or quote.bp)
            trade = self._with_retry(self.api.get_latest_trade, symbol)
            return float(trade.price)
        except Exception:
            logger.exception("Could not fetch current price for %s", symbol)
            return None

    # ------------------------------------------------------------------ #
    # Order management
    # ------------------------------------------------------------------ #
    def open_trade(self, order, trailing_atr_mult: Optional[float] = None) -> bool:
        """Submit an entry order and record it locally. `order` is a SizedOrder.

        `trailing_atr_mult` is set for the breakout/trend strategies whose stop
        trails by N x ATR; mean reversion leaves it None (fixed 1-ATR hard stop).
        """
        side = "buy" if order.direction == "long" else "sell"
        tif = "gtc" if config.is_crypto(order.symbol) else "day"
        try:
            self._with_retry(
                self.api.submit_order,
                symbol=order.symbol,
                qty=order.qty,
                side=side,
                type="market",
                time_in_force=tif,
            )
        except Exception:
            logger.exception("Failed to submit %s order for %s", side, order.symbol)
            return False

        self.open_positions[order.symbol] = OpenPosition(
            symbol=order.symbol,
            direction=order.direction,
            qty=order.qty,
            entry_price=order.entry_price,
            strategy=order.strategy,
            atr=order.atr,
            stop_price=order.stop_price,
            trailing_atr_mult=trailing_atr_mult,
        )
        logger.info(
            "OPEN %s %s qty=%s @ ~%.4f stop=%.4f (%s: %s)",
            order.direction.upper(), order.symbol, order.qty,
            order.entry_price, order.stop_price, order.strategy, order.reason,
        )
        return True

    def close_trade(self, symbol: str, exit_price: Optional[float], reason: str) -> bool:
        pos = self.open_positions.get(symbol)
        if pos is None:
            return False
        try:
            self._with_retry(self.api.close_position, _normalize(symbol))
        except Exception:
            logger.exception("Failed to close position for %s", symbol)
            return False

        if exit_price is None:
            exit_price = self.get_current_price(symbol) or pos.entry_price

        if pos.direction == "long":
            pnl = (exit_price - pos.entry_price) * pos.qty
        else:
            pnl = (pos.entry_price - exit_price) * pos.qty

        self.log_trade(pos, exit_price, pnl)
        logger.info(
            "CLOSE %s %s qty=%s @ ~%.4f pnl=%.2f (%s)",
            pos.direction.upper(), symbol, pos.qty, exit_price, pnl, reason,
        )
        self.open_positions.pop(symbol, None)
        return True

    def set_trailing_stop(self, symbol: str, new_stop: float):
        pos = self.open_positions.get(symbol)
        if pos is not None:
            pos.stop_price = new_stop

    # ------------------------------------------------------------------ #
    # CSV logging
    # ------------------------------------------------------------------ #
    def _ensure_csv_headers(self):
        if not os.path.exists(config.TRADES_CSV):
            with open(config.TRADES_CSV, "w", newline="") as f:
                csv.writer(f).writerow([
                    "timestamp", "instrument", "direction", "entry_price",
                    "exit_price", "pnl", "position_size", "strategy",
                ])
        if not os.path.exists(config.DAILY_PNL_CSV):
            with open(config.DAILY_PNL_CSV, "w", newline="") as f:
                csv.writer(f).writerow(["date", "equity", "realized_pnl_today"])

    def log_trade(self, pos: OpenPosition, exit_price: float, pnl: float):
        with open(config.TRADES_CSV, "a", newline="") as f:
            csv.writer(f).writerow([
                datetime.now(timezone.utc).isoformat(),
                pos.symbol,
                pos.direction,
                f"{pos.entry_price:.4f}",
                f"{exit_price:.4f}",
                f"{pnl:.2f}",
                pos.qty,
                pos.strategy,
            ])

    def log_daily_pnl(self, realized_today: float):
        equity = 0.0
        try:
            equity = self.get_equity()
        except Exception:
            logger.warning("Could not read equity for daily P&L log")
        with open(config.DAILY_PNL_CSV, "a", newline="") as f:
            csv.writer(f).writerow([
                datetime.now(timezone.utc).date().isoformat(),
                f"{equity:.2f}",
                f"{realized_today:.2f}",
            ])

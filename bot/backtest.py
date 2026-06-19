"""Backtesting engine for the three strategies.

Pulls ~6 months of historical bars from Alpaca for all five instruments at their
native timeframes, replays each strategy bar-by-bar under realistic execution
assumptions (0.05% slippage per fill, $0 commission), and reports per-instrument
and combined-portfolio performance. The combined run shares one account and
applies the correlation filter (no new BTC/USD long while SPY *and* QQQ are
long).

Outputs:
  * a per-instrument + combined metrics table printed to stdout,
  * flags for any strategy with a negative Sharpe ratio or > 15% max drawdown,
  * an equity-curve chart saved to backtest_results.png.

Run with:  python -m bot.backtest

The replay logic reuses the exact strategy classes and RiskManager rules from
the live bot, so a passing backtest exercises the same code that trades.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple

import pandas as pd

import config
from bot.risk_manager import RiskManager
from bot.strategies.base import ENTER_LONG, ENTER_SHORT, EXIT
from bot.strategies.mean_reversion import MeanReversionStrategy
from bot.strategies.momentum_breakout import MomentumBreakoutStrategy
from bot.strategies.trend_following import TrendFollowingStrategy

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Backtest assumptions
# --------------------------------------------------------------------------- #
INITIAL_CAPITAL = 100_000.0
SLIPPAGE = 0.0005          # 0.05% per fill, applied adversely
COMMISSION = 0.0          # Alpaca is commission-free
BACKTEST_MONTHS = 6
DRAWDOWN_FLAG = 0.15      # flag if max drawdown exceeds 15%

# Approximate number of bars per year per timeframe, for Sharpe annualisation.
# Equities trade ~6.5h/day x 252 days; crypto trades 24/7.
PERIODS_PER_YEAR = {
    "15Min": 252 * 26,    # ~26 fifteen-minute bars per equity session
    "1Hour": 24 * 365,    # crypto, round the clock
    "4Hour": 252 * 2,     # ~2 four-hour bars per equity session
}


@dataclass
class Trade:
    symbol: str
    strategy: str
    direction: str
    entry_time: object
    exit_time: object
    entry_price: float
    exit_price: float
    qty: float
    pnl: float
    reason: str


@dataclass
class _Position:
    direction: str
    qty: float
    entry_price: float
    entry_time: object
    stop_price: float
    atr: float
    strategy: str
    reason: str
    trailing_atr_mult: Optional[float]


@dataclass
class Context:
    """Mutable simulation state. Shared across symbols in the combined run."""

    equity: float
    positions: Dict[str, _Position] = field(default_factory=dict)
    trades: List[Trade] = field(default_factory=list)
    last_price: Dict[str, float] = field(default_factory=dict)
    correlation_filter: bool = False


def _strategy_registry() -> Dict[str, Tuple[object, Optional[float], str]]:
    """Map each symbol to (strategy_instance, trailing_atr_mult, timeframe)."""
    mr = MeanReversionStrategy(
        lookback=config.MEAN_REVERSION["lookback"],
        entry_std=config.MEAN_REVERSION["entry_std"],
    )
    mb = MomentumBreakoutStrategy(
        channel_period=config.MOMENTUM_BREAKOUT["channel_period"],
        volume_period=config.MOMENTUM_BREAKOUT["volume_period"],
        volume_multiple=config.MOMENTUM_BREAKOUT["volume_multiple"],
        trailing_atr_mult=config.MOMENTUM_BREAKOUT["trailing_atr_mult"],
        atr_period=config.ATR_PERIOD,
    )
    tf = TrendFollowingStrategy(
        fast_ema=config.TREND_FOLLOWING["fast_ema"],
        slow_ema=config.TREND_FOLLOWING["slow_ema"],
        trailing_atr_mult=config.TREND_FOLLOWING["trailing_atr_mult"],
        atr_period=config.ATR_PERIOD,
    )
    reg: Dict[str, Tuple[object, Optional[float], str]] = {}
    for s in config.MEAN_REVERSION["symbols"]:
        reg[s] = (mr, None, config.MEAN_REVERSION["timeframe"])
    for s in config.MOMENTUM_BREAKOUT["symbols"]:
        reg[s] = (mb, config.MOMENTUM_BREAKOUT["trailing_atr_mult"], config.MOMENTUM_BREAKOUT["timeframe"])
    for s in config.TREND_FOLLOWING["symbols"]:
        reg[s] = (tf, config.TREND_FOLLOWING["trailing_atr_mult"], config.TREND_FOLLOWING["timeframe"])
    return reg


# --------------------------------------------------------------------------- #
# Data loading
# --------------------------------------------------------------------------- #
def load_history_from_alpaca(months: int = BACKTEST_MONTHS) -> Dict[str, pd.DataFrame]:
    """Fetch `months` of bars for every instrument at its native timeframe."""
    import alpaca_trade_api as tradeapi
    from alpaca_trade_api.rest import TimeFrame, TimeFrameUnit

    api = tradeapi.REST(
        key_id=config.ALPACA_API_KEY,
        secret_key=config.ALPACA_SECRET_KEY,
        base_url=config.ALPACA_BASE_URL,
    )
    tf_map = {
        "15Min": TimeFrame(15, TimeFrameUnit.Minute),
        "1Hour": TimeFrame.Hour,
        "4Hour": TimeFrame(4, TimeFrameUnit.Hour),
    }
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=months * 31)
    start_s, end_s = start.isoformat(), end.isoformat()

    reg = _strategy_registry()
    out: Dict[str, pd.DataFrame] = {}
    for symbol, (_strategy, _trail, timeframe) in reg.items():
        tf = tf_map[timeframe]
        logger.info("Fetching %s %s bars %s..%s", symbol, timeframe, start.date(), end.date())
        if config.is_crypto(symbol):
            bars = api.get_crypto_bars(symbol, tf, start=start_s, end=end_s)
        else:
            bars = api.get_bars(symbol, tf, start=start_s, end=end_s, feed=config.ALPACA_DATA_FEED)
        df = bars.df
        if df is not None and "symbol" in df.columns:
            df = df[df["symbol"] == symbol]
        keep = [c for c in ("open", "high", "low", "close", "volume") if c in df.columns]
        out[symbol] = df[keep].copy()
    return out


# --------------------------------------------------------------------------- #
# Core replay
# --------------------------------------------------------------------------- #
class Backtester:
    def __init__(self, slippage: float = SLIPPAGE):
        self.slippage = slippage
        self.risk = RiskManager()
        self.reg = _strategy_registry()

    def _fill(self, price: float, direction: str, entering: bool) -> float:
        """Apply slippage adversely to a fill price."""
        if entering:
            # Pay up to get in: long fills higher, short fills lower.
            return price * (1 + self.slippage) if direction == "long" else price * (1 - self.slippage)
        # Give up edge to get out: long sells lower, short covers higher.
        return price * (1 - self.slippage) if direction == "long" else price * (1 + self.slippage)

    @staticmethod
    def _unrealized(pos: _Position, price: float) -> float:
        if pos.direction == "long":
            return (price - pos.entry_price) * pos.qty
        return (pos.entry_price - price) * pos.qty

    def _close(self, ctx: Context, symbol: str, raw_price: float, when, reason: str):
        pos = ctx.positions.pop(symbol, None)
        if pos is None:
            return
        fill = self._fill(raw_price, pos.direction, entering=False)
        if pos.direction == "long":
            pnl = (fill - pos.entry_price) * pos.qty
        else:
            pnl = (pos.entry_price - fill) * pos.qty
        pnl -= COMMISSION
        ctx.equity += pnl
        ctx.trades.append(Trade(
            symbol=symbol, strategy=pos.strategy, direction=pos.direction,
            entry_time=pos.entry_time, exit_time=when,
            entry_price=pos.entry_price, exit_price=fill, qty=pos.qty,
            pnl=pnl, reason=reason,
        ))

    def _open(self, ctx: Context, symbol: str, direction: str, raw_price: float,
              when, atr_value: float, trailing_mult: Optional[float], strategy: str, reason: str):
        order = self.risk.size_position(
            symbol=symbol, direction=direction, entry_price=raw_price,
            equity=ctx.equity, atr_value=atr_value,
            allow_fractional=config.is_crypto(symbol), strategy=strategy, reason=reason,
        )
        if order is None:
            return
        fill = self._fill(raw_price, direction, entering=True)
        ctx.positions[symbol] = _Position(
            direction=direction, qty=order.qty, entry_price=fill, entry_time=when,
            stop_price=order.stop_price, atr=atr_value, strategy=strategy,
            reason=reason, trailing_atr_mult=trailing_mult,
        )

    def step(self, ctx: Context, symbol: str, window: pd.DataFrame):
        """Process a single bar-close for `symbol`. `window` is data up to & incl. now."""
        strategy, trailing_mult, _tf = self.reg[symbol]
        bar = window.iloc[-1]
        when = window.index[-1]
        price = float(bar["close"])
        ctx.last_price[symbol] = price

        pos = ctx.positions.get(symbol)

        # 1) Stop management on this bar (trailing for breakout/trend, hard 1-ATR
        #    otherwise). Use the bar low/high to detect intrabar stop hits.
        if pos is not None:
            atr_value = self.risk.compute_atr(window)
            if pos.trailing_atr_mult is not None and atr_value is not None:
                new_stop = self.risk.update_trailing_stop(
                    pos.direction, price, atr_value, pos.trailing_atr_mult, pos.stop_price
                )
                pos.stop_price = new_stop
            # Intrabar stop test against the bar extreme.
            low, high = float(bar["low"]), float(bar["high"])
            hit = (pos.direction == "long" and low <= pos.stop_price) or \
                  (pos.direction == "short" and high >= pos.stop_price)
            if hit:
                self._close(ctx, symbol, pos.stop_price, when, reason="stop")
                pos = None

        # 2) Strategy signal.
        side = pos.direction if pos else None
        sig = strategy.generate_signal(symbol, window, pos is not None, side)
        if sig is None:
            return

        if sig.action == EXIT:
            if pos is not None:
                self._close(ctx, symbol, price, when, reason=sig.reason)
            return

        if sig.action in (ENTER_LONG, ENTER_SHORT):
            direction = "long" if sig.action == ENTER_LONG else "short"
            if pos is not None and pos.direction == direction:
                return
            if pos is not None and pos.direction != direction:
                self._close(ctx, symbol, price, when, reason="flip")
                pos = None
            if ctx.correlation_filter and not self.risk.passes_correlation_filter(
                symbol, direction, {s: p.direction for s, p in ctx.positions.items()}
            ):
                return
            atr_value = sig.meta.get("atr") or self.risk.compute_atr(window)
            if atr_value is None:
                return
            self._open(ctx, symbol, direction, price, when, atr_value, trailing_mult,
                       sig.strategy, sig.reason)

    # ------------------------------------------------------------------ #
    # Standalone per-instrument run (own account, no correlation filter)
    # ------------------------------------------------------------------ #
    def run_symbol(self, symbol: str, df: pd.DataFrame) -> Tuple[List[Trade], pd.Series]:
        ctx = Context(equity=INITIAL_CAPITAL, correlation_filter=False)
        curve_idx, curve_val = [], []
        for i in range(len(df)):
            window = df.iloc[: i + 1]
            self.step(ctx, symbol, window)
            pos = ctx.positions.get(symbol)
            mtm = ctx.equity + (self._unrealized(pos, float(window.iloc[-1]["close"])) if pos else 0.0)
            curve_idx.append(df.index[i])
            curve_val.append(mtm)
        # Close any position still open at the final bar.
        if symbol in ctx.positions:
            self._close(ctx, symbol, float(df.iloc[-1]["close"]), df.index[-1], reason="end of data")
            curve_val[-1] = ctx.equity
        return ctx.trades, pd.Series(curve_val, index=pd.DatetimeIndex(curve_idx))

    # ------------------------------------------------------------------ #
    # Combined run (single account, correlation filter on, merged timeline)
    # ------------------------------------------------------------------ #
    def run_combined(self, data: Dict[str, pd.DataFrame]) -> Tuple[List[Trade], pd.Series]:
        # Merge all bar-close events onto one timeline: (timestamp, symbol, idx).
        events: List[Tuple[object, str, int]] = []
        for symbol, df in data.items():
            for i, ts in enumerate(df.index):
                events.append((ts, symbol, i))
        events.sort(key=lambda e: e[0])

        ctx = Context(equity=INITIAL_CAPITAL, correlation_filter=True)
        curve_idx, curve_val = [], []
        for ts, symbol, i in events:
            window = data[symbol].iloc[: i + 1]
            self.step(ctx, symbol, window)
            # Mark the whole book to market using the latest seen price per symbol.
            unreal = sum(
                self._unrealized(p, ctx.last_price.get(s, p.entry_price))
                for s, p in ctx.positions.items()
            )
            curve_idx.append(ts)
            curve_val.append(ctx.equity + unreal)
        # Close everything at end of data.
        for symbol in list(ctx.positions):
            last = data[symbol].iloc[-1]
            self._close(ctx, symbol, float(last["close"]), data[symbol].index[-1], reason="end of data")
        if curve_val:
            curve_val[-1] = ctx.equity
        return ctx.trades, pd.Series(curve_val, index=pd.DatetimeIndex(curve_idx))


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #
@dataclass
class Metrics:
    label: str
    total_trades: int
    win_rate: float
    avg_win: float
    avg_loss: float
    profit_factor: float
    max_drawdown: float
    sharpe: float
    total_return: float


def _max_drawdown(equity: pd.Series) -> float:
    if equity.empty:
        return 0.0
    running_max = equity.cummax()
    drawdown = (equity - running_max) / running_max
    return float(drawdown.min())  # most negative; e.g. -0.12 == 12% DD


def _sharpe(equity: pd.Series, timeframe: str) -> float:
    if len(equity) < 3:
        return 0.0
    returns = equity.pct_change().dropna()
    if returns.empty or returns.std(ddof=1) == 0:
        return 0.0
    ppy = PERIODS_PER_YEAR.get(timeframe, 252)
    return float(returns.mean() / returns.std(ddof=1) * math.sqrt(ppy))


def compute_metrics(label: str, trades: List[Trade], equity: pd.Series, timeframe: str) -> Metrics:
    wins = [t.pnl for t in trades if t.pnl > 0]
    losses = [t.pnl for t in trades if t.pnl <= 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    profit_factor = (gross_win / gross_loss) if gross_loss > 0 else (float("inf") if gross_win > 0 else 0.0)
    win_rate = (len(wins) / len(trades)) if trades else 0.0
    avg_win = (gross_win / len(wins)) if wins else 0.0
    avg_loss = (-gross_loss / len(losses)) if losses else 0.0
    total_return = (equity.iloc[-1] / equity.iloc[0] - 1.0) if len(equity) else 0.0
    return Metrics(
        label=label,
        total_trades=len(trades),
        win_rate=win_rate,
        avg_win=avg_win,
        avg_loss=avg_loss,
        profit_factor=profit_factor,
        max_drawdown=_max_drawdown(equity),
        sharpe=_sharpe(equity, timeframe),
        total_return=total_return,
    )


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
def _fmt_pf(pf: float) -> str:
    return "inf" if pf == float("inf") else f"{pf:.2f}"


def print_report(per_symbol: Dict[str, Metrics], combined: Metrics) -> List[str]:
    """Print the summary table; return a list of warning flags."""
    header = (
        f"{'Instrument':<12}{'Trades':>7}{'Win%':>7}{'AvgWin':>10}"
        f"{'AvgLoss':>10}{'PF':>7}{'MaxDD%':>8}{'Sharpe':>8}{'Return%':>9}"
    )
    print("\n" + "=" * len(header))
    print("BACKTEST RESULTS  (6 months, 0.05% slippage, $0 commission)")
    print("=" * len(header))
    print(header)
    print("-" * len(header))

    def row(m: Metrics):
        print(
            f"{m.label:<12}{m.total_trades:>7}{m.win_rate * 100:>6.1f}%"
            f"{m.avg_win:>10.2f}{m.avg_loss:>10.2f}{_fmt_pf(m.profit_factor):>7}"
            f"{m.max_drawdown * 100:>7.1f}%{m.sharpe:>8.2f}{m.total_return * 100:>8.1f}%"
        )

    for sym in config.ALL_SYMBOLS:
        if sym in per_symbol:
            row(per_symbol[sym])
    print("-" * len(header))
    row(combined)
    print("=" * len(header))

    flags: List[str] = []
    for label, m in list(per_symbol.items()) + [("COMBINED", combined)]:
        if m.sharpe < 0:
            flags.append(f"[NEGATIVE SHARPE] {label}: Sharpe {m.sharpe:.2f} - review parameters.")
        if m.max_drawdown < -DRAWDOWN_FLAG:
            flags.append(
                f"[DRAWDOWN > 15%] {label}: max drawdown {m.max_drawdown * 100:.1f}% - "
                "reduce risk / adjust parameters before going live."
            )
    print("\nFLAGS")
    print("-----")
    if flags:
        for f in flags:
            print("  " + f)
        print("\n  Do NOT go live until flagged strategies are addressed.")
    else:
        print("  None. No negative Sharpe and no drawdown over 15%.")
    return flags


def plot_equity_curves(curves: Dict[str, pd.Series], combined: pd.Series,
                       path: str = "backtest_results.png"):
    try:
        import matplotlib
        matplotlib.use("Agg")  # headless
        import matplotlib.pyplot as plt
    except ImportError:
        logger.warning("matplotlib not installed; skipping chart. pip install matplotlib")
        return

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(12, 9), sharex=False)
    for sym, curve in curves.items():
        if not curve.empty:
            ax1.plot(curve.index, curve.values, label=sym, linewidth=1)
    ax1.set_title("Per-instrument equity curves (standalone, $100k each)")
    ax1.set_ylabel("Equity ($)")
    ax1.legend(loc="upper left", fontsize=8)
    ax1.grid(True, alpha=0.3)

    if not combined.empty:
        ax2.plot(combined.index, combined.values, color="black", linewidth=1.5,
                 label="Combined portfolio (correlation filter on)")
    ax2.set_title("Combined portfolio equity curve")
    ax2.set_ylabel("Equity ($)")
    ax2.set_xlabel("Time")
    ax2.legend(loc="upper left", fontsize=8)
    ax2.grid(True, alpha=0.3)

    fig.tight_layout()
    fig.savefig(path, dpi=120)
    plt.close(fig)
    print(f"\nEquity curve chart saved to {path}")


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def run_backtest(loader: Callable[[], Dict[str, pd.DataFrame]] = load_history_from_alpaca):
    data = loader()
    bt = Backtester()
    reg = _strategy_registry()

    per_symbol_metrics: Dict[str, Metrics] = {}
    curves: Dict[str, pd.Series] = {}
    for symbol, df in data.items():
        if df is None or df.empty:
            logger.warning("No data for %s; skipping", symbol)
            continue
        trades, curve = bt.run_symbol(symbol, df)
        timeframe = reg[symbol][2]
        per_symbol_metrics[symbol] = compute_metrics(symbol, trades, curve, timeframe)
        curves[symbol] = curve

    combined_trades, combined_curve = bt.run_combined(data)
    # Use the finest timeframe present for combined Sharpe annualisation.
    combined_metrics = compute_metrics("COMBINED", combined_trades, combined_curve, "1Hour")

    print_report(per_symbol_metrics, combined_metrics)
    plot_equity_curves(curves, combined_curve)
    return per_symbol_metrics, combined_metrics


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not config.ALPACA_API_KEY or not config.ALPACA_SECRET_KEY:
        raise SystemExit(
            "Missing Alpaca credentials. Copy .env.example to .env and fill in "
            "ALPACA_API_KEY / ALPACA_SECRET_KEY to pull historical data."
        )
    run_backtest()


if __name__ == "__main__":
    main()

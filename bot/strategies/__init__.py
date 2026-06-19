"""Strategy modules.

Each strategy exposes a class with a `generate_signal(symbol, df)` method that
returns a Signal (or None). Strategies are pure: they read a price DataFrame and
emit a desired action. All order placement, sizing and risk control happens
outside of them (risk_manager + portfolio).
"""

from .base import Signal

__all__ = ["Signal"]

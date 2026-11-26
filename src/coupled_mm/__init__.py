"""Backtester market makingu dla sprzężonych kontraktów energii."""

from .analysis import analyze_backtest
from .config import BacktestConfig, load_config
from .engine import BacktestEngine, BacktestResult
from .quoting import CoupledQuoteModel, QuotePlan, build_coupled_quotes

__all__ = [
    "BacktestConfig",
    "BacktestEngine",
    "BacktestResult",
    "CoupledQuoteModel",
    "QuotePlan",
    "analyze_backtest",
    "build_coupled_quotes",
    "load_config",
]
__version__ = "0.2.0"

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from .config import BacktestConfig
from .domain import BookQuote, QuoteIntent
from .quoting import CoupledQuoteModel


class CoupledMarketMaker:
    """Quotes two legs around fair values constrained by a terminal spread belief."""

    def __init__(self, config: BacktestConfig) -> None:
        self.config = config
        self.model = CoupledQuoteModel(config)

    def quote(
        self,
        timestamp: datetime,
        books: dict[str, BookQuote],
        positions: dict[str, Decimal],
    ) -> list[QuoteIntent]:
        plan = self.model.build(timestamp, books, positions)
        return [] if plan is None else list(plan.intents)

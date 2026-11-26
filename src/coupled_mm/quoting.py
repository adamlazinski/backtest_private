from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Mapping

from .config import BacktestConfig
from .domain import BookQuote, QuoteIntent, Side, ceil_to_tick, decimal, floor_to_tick
from .relation import CoupledFairValues, TerminalSpreadRelation


@dataclass(frozen=True, slots=True)
class QuotePlan:
    """Pure output of one market-making decision.

    It contains no order state and does not submit anything.  That makes the
    calculation usable in a notebook, a live adapter, or the backtest engine.
    """

    timestamp: datetime
    fair_values: CoupledFairValues
    intents: tuple[QuoteIntent, ...]


class CoupledQuoteModel:
    """Small, stateless quote calculator for any configured two-leg relation.

    The config determines the instruments and relation, e.g. ``FR - UK``, a
    half-hour versus a two-hour contract, or the default ``12:30 - 12:00``.
    ``build`` only calculates prices; risk admission, latency, and fills remain
    the responsibility of the engine.
    """

    def __init__(self, config: BacktestConfig) -> None:
        self.config = config
        self.relation = TerminalSpreadRelation(config)

    def build(
        self,
        timestamp: datetime,
        books: Mapping[str, BookQuote],
        positions: Mapping[str, Decimal],
    ) -> QuotePlan | None:
        pair = self.config.pair
        if pair.leg_a not in books or pair.leg_b not in books:
            return None

        book_a = books[pair.leg_a]
        book_b = books[pair.leg_b]
        fair_values = self.relation.evaluate(timestamp, book_a, book_b)
        reservation_a, reservation_b = self._reservations(fair_values, positions)

        intents = (
            *self._leg_intents(pair.leg_a, book_a, fair_values.leg_a, reservation_a),
            *self._leg_intents(pair.leg_b, book_b, fair_values.leg_b, reservation_b),
        )
        return QuotePlan(timestamp=timestamp, fair_values=fair_values, intents=intents)

    def _reservations(
        self,
        fair_values: CoupledFairValues,
        positions: Mapping[str, Decimal],
    ) -> tuple[Decimal, Decimal]:
        pair = self.config.pair
        instrument_a = self.config.instruments[pair.leg_a]
        instrument_b = self.config.instruments[pair.leg_b]
        position_a = decimal(positions.get(pair.leg_a, Decimal("0")))
        position_b = decimal(positions.get(pair.leg_b, Decimal("0")))
        if not position_a.is_finite() or not position_b.is_finite():
            raise ValueError("positions must be finite")
        x_a = position_a * instrument_a.mwh_per_lot
        x_b = position_b * instrument_b.mwh_per_lot

        k_common = self.config.strategy.inventory_skew_common
        k_spread = self.config.strategy.inventory_skew_spread
        diagonal = k_common + k_spread
        cross = k_common - k_spread
        return (
            fair_values.leg_a - diagonal * x_a - cross * x_b,
            fair_values.leg_b - cross * x_a - diagonal * x_b,
        )

    def _leg_intents(
        self,
        contract_id: str,
        book: BookQuote,
        fair_value: Decimal,
        reservation: Decimal,
    ) -> tuple[QuoteIntent, QuoteIntent]:
        pair = self.config.pair
        half_width = (
            self.config.strategy.half_width_a
            if contract_id == pair.leg_a
            else self.config.strategy.half_width_b
        )
        instrument = self.config.instruments[contract_id]
        bid = floor_to_tick(reservation - half_width, instrument.tick_size)
        ask = ceil_to_tick(reservation + half_width, instrument.tick_size)

        # Post-only clamp. An order may improve the touch, but never cross it.
        bid = min(bid, book.ask_price - instrument.tick_size)
        ask = max(ask, book.bid_price + instrument.tick_size)
        if not instrument.allow_negative_price:
            bid = max(bid, Decimal("0"))
            ask = max(ask, instrument.tick_size)

        quantity = self.config.strategy.order_quantity
        return (
            QuoteIntent(contract_id, Side.BID, bid, quantity, fair_value),
            QuoteIntent(contract_id, Side.ASK, ask, quantity, fair_value),
        )


def build_coupled_quotes(
    config: BacktestConfig,
    timestamp: datetime,
    books: Mapping[str, BookQuote],
    positions: Mapping[str, Decimal],
) -> QuotePlan | None:
    """One-call convenience wrapper around :class:`CoupledQuoteModel`."""

    return CoupledQuoteModel(config).build(timestamp, books, positions)

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from .config import BacktestConfig, PairConfig, SessionConfig, StrategyConfig
from .domain import BookQuote, decimal


ZERO = Decimal("0")
ONE = Decimal("1")
_MICROSECONDS_PER_DAY = 86_400_000_000
_MICROSECONDS_PER_SECOND = 1_000_000


@dataclass(frozen=True, slots=True)
class CoupledFairValues:
    """Auditable fair values for a two-leg linear relation."""

    leg_a: Decimal
    leg_b: Decimal
    observed_relation_value: Decimal
    fair_relation_value: Decimal
    target_relation_value: Decimal
    target_weight: Decimal

    @property
    def observed_spread_b_minus_a(self) -> Decimal:
        """Compatibility alias for configs using the default ``B - A`` relation."""

        return self.observed_relation_value

    @property
    def fair_spread_b_minus_a(self) -> Decimal:
        """Compatibility alias for configs using the default ``B - A`` relation."""

        return self.fair_relation_value


def _require_aware(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")


def _microseconds(value: timedelta) -> Decimal:
    total = (
        value.days * _MICROSECONDS_PER_DAY
        + value.seconds * _MICROSECONDS_PER_SECOND
        + value.microseconds
    )
    return Decimal(total)


def causal_target_weight(
    timestamp: datetime,
    signal_start: datetime,
    exit_time: datetime,
    *,
    start_weight: object = ZERO,
    end_weight: object = ONE,
    gamma: object = ONE,
) -> Decimal:
    """Return a clamped, causal convergence weight for ``timestamp``.

    The calculation uses elapsed time only. It never inspects market observations,
    and it avoids ``timedelta.total_seconds()`` so no binary float enters the path.
    """

    _require_aware(timestamp, "timestamp")
    _require_aware(signal_start, "signal_start")
    _require_aware(exit_time, "exit_time")
    if exit_time <= signal_start:
        raise ValueError("exit_time must be later than signal_start")

    start = decimal(start_weight)
    end = decimal(end_weight)
    exponent = decimal(gamma)
    if not all(value.is_finite() for value in (start, end, exponent)):
        raise ValueError("target-weight parameters must be finite")
    if not ZERO <= start <= ONE:
        raise ValueError("start_weight must be in [0, 1]")
    if not ZERO <= end <= ONE:
        raise ValueError("end_weight must be in [0, 1]")
    if end < start:
        raise ValueError("end_weight must not be smaller than start_weight")
    if exponent <= ZERO:
        raise ValueError("gamma must be positive")

    if timestamp <= signal_start:
        return start
    if timestamp >= exit_time:
        return end

    elapsed = _microseconds(timestamp - signal_start)
    duration = _microseconds(exit_time - signal_start)
    progress = elapsed / duration
    shaped_progress = progress**exponent
    return start + (end - start) * shaped_progress


def session_target_weight(
    timestamp: datetime,
    session: SessionConfig,
    strategy: StrategyConfig,
) -> Decimal:
    """Resolve the session's local signal/exit clocks for ``timestamp``'s date."""

    _require_aware(timestamp, "timestamp")
    local_timestamp = timestamp.astimezone(session.zone)
    local_date = local_timestamp.date()
    signal_start = datetime.combine(local_date, session.signal_start, tzinfo=session.zone)
    exit_time = datetime.combine(local_date, session.exit_time, tzinfo=session.zone)
    return causal_target_weight(
        timestamp,
        signal_start,
        exit_time,
        start_weight=strategy.target_weight_start,
        end_weight=strategy.target_weight_end,
        gamma=strategy.convergence_gamma,
    )


def coupled_fair_values(
    mid_a: object,
    mid_b: object,
    target_relation_value: object,
    target_weight: object,
    *,
    confidence_a: object = ONE,
    confidence_b: object = ONE,
    coefficient_a: object = Decimal("-1"),
    coefficient_b: object = ONE,
) -> CoupledFairValues:
    """Project two mids towards a weighted target ``a * A + b * B``.

    ``confidence_a`` and ``confidence_b`` are penalties for moving a leg away from
    its observed mid. Consequently, the leg with greater confidence moves less.
    The default coefficients ``a=-1, b=1`` are the familiar ``B - A`` spread.
    """

    observed_a = decimal(mid_a)
    observed_b = decimal(mid_b)
    target = decimal(target_relation_value)
    weight = decimal(target_weight)
    penalty_a = decimal(confidence_a)
    penalty_b = decimal(confidence_b)
    a = decimal(coefficient_a)
    b = decimal(coefficient_b)

    if not all(
        value.is_finite()
        for value in (observed_a, observed_b, target, weight, penalty_a, penalty_b, a, b)
    ):
        raise ValueError("fair-value inputs must be finite")
    if not ZERO <= weight <= ONE:
        raise ValueError("target_weight must be in [0, 1]")
    if penalty_a <= ZERO or penalty_b <= ZERO:
        raise ValueError("confidences must be positive")
    if a == ZERO or b == ZERO:
        raise ValueError("relation coefficients must be finite and non-zero")

    observed_relation = a * observed_a + b * observed_b
    relation_adjustment = weight * (target - observed_relation)
    denominator = (a * a / penalty_a) + (b * b / penalty_b)
    adjustment_a = relation_adjustment * (a / penalty_a) / denominator
    adjustment_b = relation_adjustment * (b / penalty_b) / denominator

    fair_a = observed_a + adjustment_a
    fair_b = observed_b + adjustment_b
    fair_relation = a * fair_a + b * fair_b

    return CoupledFairValues(
        leg_a=fair_a,
        leg_b=fair_b,
        observed_relation_value=observed_relation,
        fair_relation_value=fair_relation,
        target_relation_value=target,
        target_weight=weight,
    )


def fair_values_from_config(
    mid_a: object,
    mid_b: object,
    timestamp: datetime,
    pair: PairConfig,
    session: SessionConfig,
    strategy: StrategyConfig,
) -> CoupledFairValues:
    """Convenience adapter joining the causal schedule and pair configuration."""

    weight = session_target_weight(timestamp, session, strategy)
    return coupled_fair_values(
        mid_a,
        mid_b,
        pair.target_relation_value,
        weight,
        confidence_a=strategy.confidence_a,
        confidence_b=strategy.confidence_b,
        coefficient_a=pair.coefficient_a,
        coefficient_b=pair.coefficient_b,
    )


class TerminalSpreadRelation:
    """State-free relation facade consumed by the quoting strategy."""

    def __init__(self, config: BacktestConfig) -> None:
        self.config = config

    def weight(self, timestamp: datetime) -> Decimal:
        return session_target_weight(timestamp, self.config.session, self.config.strategy)

    def evaluate(
        self,
        timestamp: datetime,
        book_a: BookQuote,
        book_b: BookQuote,
    ) -> CoupledFairValues:
        pair = self.config.pair
        if book_a.contract_id != pair.leg_a or book_b.contract_id != pair.leg_b:
            raise ValueError(
                "books must be ordered as the configured leg_a and leg_b contracts"
            )
        return fair_values_from_config(
            book_a.mid,
            book_b.mid,
            timestamp,
            pair,
            self.config.session,
            self.config.strategy,
        )

    def fair_values(
        self,
        timestamp: datetime,
        book_a: BookQuote,
        book_b: BookQuote,
    ) -> tuple[Decimal, Decimal]:
        values = self.evaluate(timestamp, book_a, book_b)
        return values.leg_a, values.leg_b

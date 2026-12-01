from __future__ import annotations

import csv
import json
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from heapq import heapify, heappop, heappush
from pathlib import Path
from typing import Iterable

from .config import BacktestConfig
from .domain import (
    BookQuote,
    EquityPoint,
    Fill,
    FillKind,
    MarketEvent,
    Order,
    Side,
    TimerEvent,
    TimerKind,
    Trade,
    ZERO,
)
from .execution import OrderManager
from .portfolio import Portfolio
from .risk import RiskManager
from .strategy import CoupledMarketMaker


@dataclass(frozen=True, slots=True)
class SessionResult:
    local_date: str
    exit_timestamp: str
    status: str
    actual_relation_value: Decimal | None
    target_relation_value: Decimal
    relation_error: Decimal | None
    message: str = ""
    net_pnl: Decimal | None = None
    fees: Decimal = ZERO
    maker_execution_edge: Decimal = ZERO
    exit_execution_edge: Decimal = ZERO
    common_mtm_pnl: Decimal = ZERO
    spread_mtm_pnl: Decimal = ZERO
    pnl_identity_error: Decimal | None = None
    pnl_by_contract: dict[str, dict[str, Decimal | None]] = field(default_factory=dict)

    @property
    def actual_spread_b_minus_a(self) -> Decimal | None:
        """Compatibility alias for the default ``B - A`` relation."""

        return self.actual_relation_value

    @property
    def target_spread_b_minus_a(self) -> Decimal:
        """Compatibility alias for the default ``B - A`` relation."""

        return self.target_relation_value

    @property
    def forecast_error(self) -> Decimal | None:
        """Compatibility alias for relation error."""

        return self.relation_error


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, time):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


@dataclass(slots=True)
class BacktestResult:
    summary: dict[str, object]
    fills: list[Fill]
    orders: list[Order]
    equity_curve: list[EquityPoint]
    sessions: list[SessionResult]

    def write(self, output_dir: str | Path) -> None:
        destination = Path(output_dir)
        destination.mkdir(parents=True, exist_ok=True)
        with (destination / "summary.json").open("w", encoding="utf-8") as handle:
            json.dump(_jsonable(self.summary), handle, indent=2, ensure_ascii=False)
            handle.write("\n")

        with (destination / "fills.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=[
                    "timestamp",
                    "order_id",
                    "contract_id",
                    "side",
                    "price",
                    "quantity",
                    "fee",
                    "kind",
                    "reason",
                    "reference_mid",
                ],
            )
            writer.writeheader()
            for fill in self.fills:
                writer.writerow(
                    {
                        "timestamp": fill.timestamp.isoformat(),
                        "order_id": fill.order_id,
                        "contract_id": fill.contract_id,
                        "side": fill.side.value,
                        "price": str(fill.price),
                        "quantity": str(fill.quantity),
                        "fee": str(fill.fee),
                        "kind": fill.kind.value,
                        "reason": fill.reason,
                        "reference_mid": (
                            "" if fill.reference_mid is None else str(fill.reference_mid)
                        ),
                    }
                )

        with (destination / "orders.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=[
                    "order_id",
                    "contract_id",
                    "side",
                    "price",
                    "quantity",
                    "remaining",
                    "submitted_at",
                    "active_at",
                    "activated_at",
                    "status",
                    "cancel_requested_at",
                    "cancel_effective_at",
                    "queue_ahead",
                    "closed_at",
                    "reason",
                ],
            )
            writer.writeheader()
            for order in self.orders:
                writer.writerow(
                    {
                        "order_id": order.order_id,
                        "contract_id": order.contract_id,
                        "side": order.side.value,
                        "price": str(order.price),
                        "quantity": str(order.quantity),
                        "remaining": str(order.remaining),
                        "submitted_at": order.submitted_at.isoformat(),
                        "active_at": order.active_at.isoformat(),
                        "activated_at": (
                            "" if order.activated_at is None else order.activated_at.isoformat()
                        ),
                        "status": order.status.value,
                        "cancel_requested_at": (
                            ""
                            if order.cancel_requested_at is None
                            else order.cancel_requested_at.isoformat()
                        ),
                        "cancel_effective_at": (
                            ""
                            if order.cancel_effective_at is None
                            else order.cancel_effective_at.isoformat()
                        ),
                        "queue_ahead": "" if order.queue_ahead is None else str(order.queue_ahead),
                        "closed_at": (
                            "" if order.closed_at is None else order.closed_at.isoformat()
                        ),
                        "reason": order.reason,
                    }
                )

        with (destination / "equity.csv").open("w", newline="", encoding="utf-8") as handle:
            fieldnames = list(asdict(self.equity_curve[0])) if self.equity_curve else ["timestamp"]
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            for point in self.equity_curve:
                row = asdict(point)
                row["timestamp"] = point.timestamp.isoformat()
                for key, value in row.items():
                    if isinstance(value, Decimal):
                        row[key] = str(value)
                writer.writerow(row)

        with (destination / "sessions.json").open("w", encoding="utf-8") as handle:
            json.dump(_jsonable([asdict(session) for session in self.sessions]), handle, indent=2)
            handle.write("\n")


class BacktestEngine:
    """Causal, timestamp-batched replay for a two-contract market maker."""

    def __init__(self, config: BacktestConfig) -> None:
        self.config = config
        self.portfolio = Portfolio(config.instruments)
        self.order_manager = OrderManager(config)
        self.risk = RiskManager(config.pair, config.instruments, config.risk)
        self.strategy = CoupledMarketMaker(config)
        self.books: dict[str, BookQuote] = {}
        self.equity_curve: list[EquityPoint] = []
        self.sessions: list[SessionResult] = []
        self._last_quote_decision: dict[date, datetime] = {}
        self._exited_dates: set[date] = set()
        self._session_accounting_start: dict[date, dict[str, object]] = {}

    def _session_times(self, local_date: date) -> tuple[datetime, datetime]:
        zone = self.config.session.zone
        exit_timestamp = datetime.combine(local_date, self.config.session.exit_time, tzinfo=zone)
        cutoff = exit_timestamp - timedelta(
            milliseconds=self.config.session.cancel_before_exit_ms
        )
        return cutoff, exit_timestamp

    def _initial_timers(self, events: Iterable[MarketEvent]) -> list[TimerEvent]:
        dates = {
            event.timestamp.astimezone(self.config.session.zone).date()
            for event in events
        }
        timers: list[TimerEvent] = []
        for local_date in sorted(dates):
            cutoff, exit_timestamp = self._session_times(local_date)
            if self.config.strategy.quote_interval_ms > 0:
                quote_start = datetime.combine(
                    local_date,
                    self.config.session.quote_start,
                    tzinfo=self.config.session.zone,
                )
                timers.append(TimerEvent(quote_start, TimerKind.DECISION))
            timers.append(TimerEvent(cutoff, TimerKind.QUOTE_CUTOFF))
            timers.append(TimerEvent(exit_timestamp, TimerKind.EXIT))
        return timers

    def _books_fresh(self, timestamp: datetime) -> bool:
        for contract_id in self.config.instruments:
            book = self.books.get(contract_id)
            if book is None:
                return False
            if (
                book.timestamp.astimezone(self.config.session.zone).date()
                != timestamp.astimezone(self.config.session.zone).date()
            ):
                return False
            age_ms = Decimal(str((timestamp - book.timestamp).total_seconds())) * Decimal("1000")
            if age_ms < 0 or age_ms >= self.config.session.max_quote_age_ms:
                return False
        return True

    def _can_quote(self, timestamp: datetime) -> bool:
        local = timestamp.astimezone(self.config.session.zone)
        if local.date() in self._exited_dates:
            return False
        cutoff, _ = self._session_times(local.date())
        quote_start = datetime.combine(
            local.date(), self.config.session.quote_start, tzinfo=self.config.session.zone
        )
        return quote_start <= timestamp < cutoff

    def _expire_stale_orders_before(self, timestamp: datetime) -> None:
        """Replay the cancel timer that would have fired between sparse events.

        We do this lazily instead of materialising one expiry event for every L1
        update.  If the last book of either leg expired strictly before the next
        event, cancellation is timestamped at that historical expiry, preserving
        the configured cancel/fill race without doubling a large event stream.
        """
        if not self.order_manager.open_orders():
            return
        required = set(self.config.instruments)
        if not required.issubset(self.books):
            return
        max_age = timedelta(milliseconds=self.config.session.max_quote_age_ms)
        expiry = min(self.books[key].timestamp + max_age for key in required)
        if expiry < timestamp:
            self.order_manager.cancel_all(expiry)

    def _record_fills(self, fills: Iterable[Fill]) -> int:
        count_fills = 0
        for fill in fills:
            self.portfolio.apply_fill(fill)
            count_fills += 1
        return count_fills

    def _taker_fee(self, contract_id: str, price: Decimal, quantity: Decimal) -> Decimal:
        instrument = self.config.instruments[contract_id]
        mwh = quantity * instrument.mwh_per_lot
        return (
            mwh * self.config.execution.taker_fee_per_mwh
            + abs(price * mwh) * self.config.execution.taker_fee_rate
        )

    def _exit_session(self, timestamp: datetime) -> None:
        local_date = timestamp.astimezone(self.config.session.zone).date()
        if local_date in self._exited_dates:
            return
        self.order_manager.cancel_all(timestamp)
        self.order_manager.advance_through(timestamp, self.books)

        pair = self.config.pair
        actual_relation: Decimal | None = None
        relation_error: Decimal | None = None
        books_fresh = self._books_fresh(timestamp)
        if books_fresh:
            actual_relation = pair.relation_value(
                self.books[pair.leg_a].mid,
                self.books[pair.leg_b].mid,
            )
            relation_error = actual_relation - pair.target_relation_value

        problems: list[str] = []
        if not books_fresh:
            problems.append("missing or stale book at scheduled exit")
        if self.order_manager.open_orders():
            problems.append("passive orders still open at exit")
        has_inventory = any(self.portfolio.quantity(key) != 0 for key in self.config.instruments)
        if has_inventory and not books_fresh:
            problems.append("cannot liquidate inventory")
        if has_inventory and books_fresh:
            for contract_id in self.config.instruments:
                position = self.portfolio.quantity(contract_id)
                if position == 0:
                    continue
                book = self.books[contract_id]
                visible_exit_size = book.bid_size if position > 0 else book.ask_size
                if abs(position) > visible_exit_size:
                    problems.append(
                        f"insufficient L1 exit depth for {contract_id}: "
                        f"need {abs(position)}, visible {visible_exit_size}"
                    )

        if not problems:
            for contract_id, instrument in self.config.instruments.items():
                position = self.portfolio.quantity(contract_id)
                if position == 0:
                    continue
                book = self.books[contract_id]
                slip = instrument.tick_size * self.config.execution.exit_slippage_ticks
                if position > 0:
                    side = Side.ASK
                    price = book.bid_price - slip
                else:
                    side = Side.BID
                    price = book.ask_price + slip
                quantity = abs(position)
                fill = Fill(
                    timestamp=timestamp,
                    order_id=f"EXIT-{local_date.isoformat()}-{contract_id}",
                    contract_id=contract_id,
                    side=side,
                    price=price,
                    quantity=quantity,
                    fee=self._taker_fee(contract_id, price, quantity),
                    kind=FillKind.EXIT,
                    reason="scheduled_exit",
                    reference_mid=book.mid,
                )
                self.order_manager.fills.append(fill)
                self.portfolio.apply_fill(fill)

        status = "complete" if not problems else "incomplete_exit"
        session_pnl = self._session_pnl(local_date, status)
        self.sessions.append(
            SessionResult(
                local_date=local_date.isoformat(),
                exit_timestamp=timestamp.isoformat(),
                status=status,
                actual_relation_value=actual_relation,
                target_relation_value=pair.target_relation_value,
                relation_error=relation_error,
                message="; ".join(problems),
                net_pnl=session_pnl["net_pnl"],
                fees=session_pnl["fees"],
                maker_execution_edge=session_pnl["maker_execution_edge"],
                exit_execution_edge=session_pnl["exit_execution_edge"],
                common_mtm_pnl=session_pnl["common_mtm_pnl"],
                spread_mtm_pnl=session_pnl["spread_mtm_pnl"],
                pnl_identity_error=session_pnl["pnl_identity_error"],
                pnl_by_contract=session_pnl["pnl_by_contract"],
            )
        )
        self._exited_dates.add(local_date)

    def _record_equity(self, timestamp: datetime) -> None:
        pair = self.config.pair
        exposures = self.risk.exposures(self.portfolio.quantities())
        self.equity_curve.append(
            EquityPoint(
                timestamp=timestamp,
                cash=self.portfolio.cash,
                equity_mid=self.portfolio.equity_mid(self.books),
                equity_liquidation=self._marked_liquidation_equity(),
                position_a=self.portfolio.quantity(pair.leg_a),
                position_b=self.portfolio.quantity(pair.leg_b),
                common_mwh=exposures.common_mwh,
                spread_mwh=exposures.spread_mwh,
                gross_mwh=exposures.gross_mwh,
            )
        )

    def _marked_liquidation_equity(self) -> Decimal | None:
        """Executable diagnostic mark including configured slippage and taker fees."""
        if not all(contract_id in self.books for contract_id in self.config.instruments):
            return None
        value = self.portfolio.cash
        for contract_id, instrument in self.config.instruments.items():
            position = self.portfolio.quantity(contract_id)
            if position == 0:
                continue
            book = self.books[contract_id]
            available = book.bid_size if position > 0 else book.ask_size
            if abs(position) > available:
                return None
            slip = instrument.tick_size * self.config.execution.exit_slippage_ticks
            price = book.bid_price - slip if position > 0 else book.ask_price + slip
            quantity = abs(position)
            value += position * instrument.mwh_per_lot * price
            value -= self._taker_fee(contract_id, price, quantity)
        return value

    @staticmethod
    def _normalise_intervals(
        intervals: list[tuple[datetime, datetime]],
    ) -> list[tuple[datetime, datetime]]:
        merged: list[tuple[datetime, datetime]] = []
        for start, end in sorted(intervals):
            if end <= start:
                continue
            if not merged or start > merged[-1][1]:
                merged.append((start, end))
                continue
            previous_start, previous_end = merged[-1]
            merged[-1] = (previous_start, max(previous_end, end))
        return merged

    @staticmethod
    def _intersect_intervals(
        left: list[tuple[datetime, datetime]],
        right: list[tuple[datetime, datetime]],
    ) -> list[tuple[datetime, datetime]]:
        intersections: list[tuple[datetime, datetime]] = []
        left_index = 0
        right_index = 0
        while left_index < len(left) and right_index < len(right):
            start = max(left[left_index][0], right[right_index][0])
            end = min(left[left_index][1], right[right_index][1])
            if end > start:
                intersections.append((start, end))
            if left[left_index][1] <= right[right_index][1]:
                left_index += 1
            else:
                right_index += 1
        return intersections

    @staticmethod
    def _interval_seconds(intervals: list[tuple[datetime, datetime]]) -> Decimal:
        return sum(
            (Decimal(str((end - start).total_seconds())) for start, end in intervals),
            ZERO,
        )

    def _execution_metrics(self) -> tuple[dict[str, object], dict[str, object]]:
        windows: list[tuple[datetime, datetime]] = []
        for session in self.sessions:
            local_date = date.fromisoformat(session.local_date)
            cutoff, _ = self._session_times(local_date)
            quote_start = datetime.combine(
                local_date,
                self.config.session.quote_start,
                tzinfo=self.config.session.zone,
            )
            windows.append((quote_start, cutoff))
        quote_window_seconds = self._interval_seconds(windows)

        intervals_by_key: dict[tuple[str, Side], list[tuple[datetime, datetime]]] = {}
        for contract_id in self.config.instruments:
            for side in (Side.BID, Side.ASK):
                intervals: list[tuple[datetime, datetime]] = []
                for order in self.order_manager.orders.values():
                    if (
                        order.contract_id != contract_id
                        or order.side is not side
                        or order.activated_at is None
                        or order.closed_at is None
                    ):
                        continue
                    for window_start, window_end in windows:
                        start = max(order.activated_at, window_start)
                        end = min(order.closed_at, window_end)
                        if end > start:
                            intervals.append((start, end))
                intervals_by_key[(contract_id, side)] = self._normalise_intervals(intervals)

        by_contract: dict[str, object] = {}
        pair_intervals: list[tuple[datetime, datetime]] | None = None
        for contract_id in self.config.instruments:
            side_metrics: dict[str, object] = {}
            contract_intervals: list[tuple[datetime, datetime]] | None = None
            contract_orders = [
                order
                for order in self.order_manager.orders.values()
                if order.contract_id == contract_id
            ]
            live_durations = [
                Decimal(str((order.closed_at - order.activated_at).total_seconds()))
                for order in contract_orders
                if order.activated_at is not None
                and order.closed_at is not None
                and order.closed_at >= order.activated_at
            ]
            for side in (Side.BID, Side.ASK):
                intervals = intervals_by_key[(contract_id, side)]
                live_seconds = self._interval_seconds(intervals)
                touch_seconds = self.order_manager.seconds_at_touch[(contract_id, side)]
                side_metrics[side.value] = {
                    "live_seconds": live_seconds,
                    "quote_uptime_ratio": (
                        None
                        if quote_window_seconds == 0
                        else live_seconds / quote_window_seconds
                    ),
                    "seconds_at_touch": touch_seconds,
                    "touch_share_of_live": (
                        None if live_seconds == 0 else touch_seconds / live_seconds
                    ),
                }
                contract_intervals = (
                    intervals
                    if contract_intervals is None
                    else self._intersect_intervals(contract_intervals, intervals)
                )
                pair_intervals = (
                    intervals
                    if pair_intervals is None
                    else self._intersect_intervals(pair_intervals, intervals)
                )
            two_sided_seconds = self._interval_seconds(contract_intervals or [])
            by_contract[contract_id] = {
                "quote_window_seconds": quote_window_seconds,
                "bid": side_metrics[Side.BID.value],
                "ask": side_metrics[Side.ASK.value],
                "two_sided_live_seconds": two_sided_seconds,
                "two_sided_quote_uptime_ratio": (
                    None
                    if quote_window_seconds == 0
                    else two_sided_seconds / quote_window_seconds
                ),
                "activated_orders": sum(
                    order.activated_at is not None for order in contract_orders
                ),
                "rejected_orders": sum(
                    order.status.value == "rejected" for order in contract_orders
                ),
                "cancel_requests": sum(
                    order.cancel_requested_at is not None for order in contract_orders
                ),
                "replace_requests": self.order_manager.replace_requests_by_contract[
                    contract_id
                ],
                "average_live_seconds": (
                    None
                    if not live_durations
                    else sum(live_durations, ZERO) / Decimal(len(live_durations))
                ),
            }

        pair_seconds = self._interval_seconds(pair_intervals or [])
        pair_metrics = {
            "quote_window_seconds": quote_window_seconds,
            "four_sided_live_seconds": pair_seconds,
            "four_sided_quote_uptime_ratio": (
                None if quote_window_seconds == 0 else pair_seconds / quote_window_seconds
            ),
        }
        return by_contract, pair_metrics

    def _session_pnl(
        self,
        local_date: date,
        status: str,
    ) -> dict[str, object]:
        start = self._session_accounting_start[local_date]
        end = self.portfolio.accounting_snapshot()
        start_contracts = start["contracts"]
        end_contracts = end["contracts"]
        assert isinstance(start_contracts, dict) and isinstance(end_contracts, dict)

        positions_flat = all(
            start_contracts[contract_id]["position_lots"] == 0
            and end_contracts[contract_id]["position_lots"] == 0
            for contract_id in self.config.instruments
        )
        realised = status == "complete" and positions_flat
        by_contract: dict[str, dict[str, Decimal | None]] = {}
        for contract_id in self.config.instruments:
            contract_start = start_contracts[contract_id]
            contract_end = end_contracts[contract_id]

            def contract_delta(key: str) -> Decimal:
                return Decimal(contract_end[key]) - Decimal(contract_start[key])

            maker_edge = contract_delta("maker_execution_edge")
            exit_edge = contract_delta("exit_execution_edge")
            mark_mtm = contract_delta("mark_mtm_pnl")
            fees = contract_delta("fees")
            cash = contract_delta("cash")
            decomposed = maker_edge + exit_edge + mark_mtm - fees
            by_contract[contract_id] = {
                "net_pnl": cash if realised else None,
                "cash": cash,
                "realized_gross": contract_delta("realized_gross"),
                "fees": fees,
                "maker_fees": contract_delta("maker_fees"),
                "exit_fees": contract_delta("exit_fees"),
                "execution_edge": maker_edge + exit_edge,
                "maker_execution_edge": maker_edge,
                "exit_execution_edge": exit_edge,
                "mark_mtm_pnl": mark_mtm,
                "decomposed_pnl": decomposed,
                "pnl_identity_error": cash - decomposed if realised else None,
                "turnover_mwh": contract_delta("turnover_mwh"),
                "turnover_notional": contract_delta("turnover_notional"),
            }

        def delta(key: str) -> Decimal:
            return Decimal(end[key]) - Decimal(start[key])

        maker_edge = delta("maker_execution_edge")
        exit_edge = delta("exit_execution_edge")
        common_mtm = delta("common_mtm_pnl")
        spread_mtm = delta("spread_mtm_pnl")
        fees = delta("fees")
        cash = delta("cash")
        decomposed = maker_edge + exit_edge + common_mtm + spread_mtm - fees
        return {
            "net_pnl": cash if realised else None,
            "fees": fees,
            "maker_execution_edge": maker_edge,
            "exit_execution_edge": exit_edge,
            "common_mtm_pnl": common_mtm,
            "spread_mtm_pnl": spread_mtm,
            "pnl_identity_error": cash - decomposed if realised else None,
            "pnl_by_contract": by_contract,
        }

    def _summary(self) -> dict[str, object]:
        pair = self.config.pair
        execution_by_contract, pair_quote_metrics = self._execution_metrics()
        pnl_by_contract = self.portfolio.pnl_by_contract(self.books)
        liquidation_values = [
            point.equity_liquidation
            for point in self.equity_curve
            if point.equity_liquidation is not None
        ]
        peak: Decimal | None = None
        max_drawdown = ZERO
        for value in liquidation_values:
            peak = value if peak is None else max(peak, value)
            max_drawdown = max(max_drawdown, peak - value)
        max_common = max((abs(point.common_mwh) for point in self.equity_curve), default=ZERO)
        max_spread = max((abs(point.spread_mwh) for point in self.equity_curve), default=ZERO)
        max_gross = max((point.gross_mwh for point in self.equity_curve), default=ZERO)
        max_leg_a = max((abs(point.position_a) for point in self.equity_curve), default=ZERO)
        max_leg_b = max((abs(point.position_b) for point in self.equity_curve), default=ZERO)
        seconds_with_common_exposure = ZERO
        for left, right in zip(self.equity_curve, self.equity_curve[1:]):
            if left.common_mwh != 0:
                seconds_with_common_exposure += Decimal(
                    str((right.timestamp - left.timestamp).total_seconds())
                )

        final_mid = self.portfolio.equity_mid(self.books) if self.books else None
        final_liquidation = self._marked_liquidation_equity() if self.books else None
        positions_flat = all(
            position.quantity == 0 for position in self.portfolio.positions.values()
        )
        sessions_complete = bool(self.sessions) and all(
            session.status == "complete" for session in self.sessions
        )
        net_pnl = self.portfolio.cash if positions_flat and sessions_complete else None
        decomposition = (
            self.portfolio.execution_edge
            + self.portfolio.common_mtm_pnl
            + self.portfolio.spread_mtm_pnl
            - self.portfolio.total_fees
        )
        liquidation_haircut = (
            None
            if final_mid is None or final_liquidation is None
            else final_mid - final_liquidation
        )
        mid_identity_error = None if final_mid is None else final_mid - decomposition
        identity_error = (
            None
            if net_pnl is None or liquidation_haircut is None
            else net_pnl - (decomposition - liquidation_haircut)
        )
        maker_fills = [fill for fill in self.order_manager.fills if fill.kind is FillKind.MAKER]
        exit_fills = [fill for fill in self.order_manager.fills if fill.kind is FillKind.EXIT]
        maker_fees = sum((fill.fee for fill in maker_fills), ZERO)
        exit_fees = sum((fill.fee for fill in exit_fills), ZERO)
        forced_exit_edge = sum(
            (
                (
                    (fill.reference_mid - fill.price)
                    if fill.side is Side.BID
                    else (fill.price - fill.reference_mid)
                )
                * fill.quantity
                * self.config.instruments[fill.contract_id].mwh_per_lot
                for fill in exit_fills
                if fill.reference_mid is not None
            ),
            ZERO,
        )
        return {
            "status": (
                "complete"
                if self.sessions and all(session.status == "complete" for session in self.sessions)
                else "incomplete"
            ),
            "net_pnl": net_pnl,
            "marked_mid_pnl": final_mid,
            "marked_liquidation_pnl": final_liquidation,
            "cash": self.portfolio.cash,
            "fees": self.portfolio.total_fees,
            "maker_fees": maker_fees,
            "exit_fees": exit_fees,
            "execution_edge": self.portfolio.execution_edge,
            "maker_execution_edge": self.portfolio.maker_execution_edge,
            "exit_execution_edge": self.portfolio.exit_execution_edge,
            "forced_exit_edge": forced_exit_edge,
            "common_mtm_pnl": self.portfolio.common_mtm_pnl,
            "spread_mtm_pnl": self.portfolio.spread_mtm_pnl,
            "terminal_liquidation_haircut": liquidation_haircut,
            "mid_pnl_identity_error": mid_identity_error,
            "pnl_identity_error": identity_error,
            "realized_gross": sum(
                (position.realized_gross for position in self.portfolio.positions.values()), ZERO
            ),
            "turnover_mwh": self.portfolio.turnover_mwh,
            "turnover_notional": self.portfolio.turnover_notional,
            "total_fills": len(self.order_manager.fills),
            "maker_fills": len(maker_fills),
            "exit_fills": len(exit_fills),
            "orders_submitted": len(self.order_manager.orders),
            "post_only_rejects": self.order_manager.n_post_only_rejects,
            "risk_rejects": self.order_manager.n_risk_rejects,
            "cancel_requests": self.order_manager.n_cancel_requests,
            "replace_requests": self.order_manager.n_replace_requests,
            "max_drawdown_liquidation": max_drawdown,
            "max_abs_common_mwh": max_common,
            "max_abs_spread_mwh": max_spread,
            "max_gross_mwh": max_gross,
            "seconds_with_common_exposure": seconds_with_common_exposure,
            "max_abs_position_lots": {pair.leg_a: max_leg_a, pair.leg_b: max_leg_b},
            "end_positions": self.portfolio.quantities(),
            "pnl_by_contract": pnl_by_contract,
            "execution_by_contract": execution_by_contract,
            "pair_quote_uptime": pair_quote_metrics,
            "fill_model": self.config.execution.fill_model,
            "relation_name": pair.relation_name,
            "relation_coefficients": {
                pair.leg_a: pair.coefficient_a,
                pair.leg_b: pair.coefficient_b,
            },
            "target_relation_value": pair.target_relation_value,
            # Compatibility key for older consumers of the default B-A config.
            "target_spread_b_minus_a": pair.target_spread_b_minus_a,
            "sessions": [asdict(session) for session in self.sessions],
        }

    def run(self, events: Iterable[MarketEvent]) -> BacktestResult:
        market_events = list(events)
        if not market_events:
            raise ValueError("cannot run an empty event stream")
        allowed = set(self.config.instruments)
        unknown = {event.contract_id for event in market_events} - allowed
        if unknown:
            raise ValueError(f"event stream contains unknown contracts: {sorted(unknown)}")

        grouped: dict[datetime, list[MarketEvent | TimerEvent]] = defaultdict(list)
        for event in market_events:
            grouped[event.timestamp].append(event)
        for timer in self._initial_timers(market_events):
            grouped[timer.timestamp].append(timer)
        pending_timestamps = list(grouped)
        heapify(pending_timestamps)
        previous_timestamp: datetime | None = None

        def schedule_timer(timestamp: datetime, kind: TimerKind) -> None:
            existing = grouped.get(timestamp)
            if existing is None:
                grouped[timestamp] = [TimerEvent(timestamp, kind)]
                heappush(pending_timestamps, timestamp)
                return
            if not any(isinstance(event, TimerEvent) and event.kind is kind for event in existing):
                existing.append(TimerEvent(timestamp, kind))

        while pending_timestamps:
            timestamp = heappop(pending_timestamps)
            batch = grouped.pop(timestamp)
            local_date = timestamp.astimezone(self.config.session.zone).date()
            if local_date not in self._session_accounting_start:
                self._session_accounting_start[local_date] = (
                    self.portfolio.accounting_snapshot()
                )
            trades = sorted(
                (event for event in batch if isinstance(event, Trade)),
                key=lambda event: (event.sequence, event.contract_id, event.source_row),
            )
            quotes = [event for event in batch if isinstance(event, BookQuote)]
            timers = sorted(
                (event for event in batch if isinstance(event, TimerEvent)),
                key=lambda event: {
                    TimerKind.DECISION: 0,
                    TimerKind.RECONCILE: 1,
                    TimerKind.QUOTE_CUTOFF: 2,
                    TimerKind.EXIT: 3,
                }[event.kind],
            )

            self._expire_stale_orders_before(timestamp)
            self.order_manager.advance_before(timestamp, self.books)
            if previous_timestamp is not None and self._can_quote(previous_timestamp):
                self.order_manager.record_touch_interval(
                    previous_timestamp,
                    timestamp,
                    self.books,
                )
            eligible_ids = self.order_manager.eligible_order_ids(timestamp)
            fills_in_batch = 0

            # Trade prints are matched against orders that existed before this timestamp.
            for trade in trades:
                fills_in_batch += self._record_fills(
                    self.order_manager.match_trade(trade, eligible_ids, self.books)
                )

            # The timestamp is atomic across legs: use the final quote per contract,
            # then call the strategy once. This makes CSV row ordering irrelevant.
            final_quotes: dict[str, BookQuote] = {}
            for quote in quotes:
                previous = final_quotes.get(quote.contract_id)
                if previous is None or (quote.sequence, quote.source_row) > (
                    previous.sequence,
                    previous.source_row,
                ):
                    final_quotes[quote.contract_id] = quote
            if final_quotes:
                old_books = dict(self.books)
                new_books = dict(self.books)
                new_books.update(final_quotes)
                self.portfolio.record_mark_move(
                    old_books,
                    new_books,
                    self.config.pair.leg_a,
                    self.config.pair.leg_b,
                )
                self.books = new_books
                fills_in_batch += self._record_fills(
                    self.order_manager.match_quote_through_batch(
                        quotes,
                        final_quotes,
                        eligible_ids,
                    )
                )

            # An activation tied with this market batch becomes live only afterwards;
            # a cancellation tied with it can still have filled above.
            self.order_manager.advance_through(timestamp, self.books)

            for timer in timers:
                if timer.kind in {TimerKind.DECISION, TimerKind.RECONCILE}:
                    pass
                elif timer.kind is TimerKind.QUOTE_CUTOFF:
                    self.order_manager.cancel_all(timestamp)
                    self.order_manager.advance_through(timestamp, self.books)
                else:
                    self._exit_session(timestamp)

            if self._can_quote(timestamp):
                if not self._books_fresh(timestamp):
                    self.order_manager.reconcile([], timestamp, lambda _intent, _orders: False)
                else:
                    last_decision = self._last_quote_decision.get(local_date)
                    elapsed_ms = (
                        None
                        if last_decision is None
                        else (timestamp - last_decision).total_seconds() * 1000
                    )
                    interval_ms = self.config.strategy.quote_interval_ms
                    replacement_due = any(
                        timer.kind is TimerKind.RECONCILE for timer in timers
                    )
                    regular_decision_due = (
                        last_decision is None
                        or fills_in_batch > 0
                        or interval_ms == 0
                        or elapsed_ms >= interval_ms
                        or (not replacement_due and not self.order_manager.open_orders())
                    )
                    if regular_decision_due or replacement_due:
                        intents = self.strategy.quote(
                            timestamp,
                            self.books,
                            self.portfolio.quantities(),
                        )
                        replacement_times = self.order_manager.reconcile(
                            intents,
                            timestamp,
                            lambda intent, orders: self.risk.allow_order(
                                self.portfolio.quantities(), orders, intent
                            ),
                        )
                        cutoff, _ = self._session_times(local_date)
                        for replacement_time in replacement_times:
                            if timestamp < replacement_time < cutoff:
                                schedule_timer(replacement_time, TimerKind.RECONCILE)
                        if regular_decision_due:
                            self._last_quote_decision[local_date] = timestamp
                            if interval_ms > 0:
                                next_decision = timestamp + timedelta(milliseconds=interval_ms)
                                if next_decision < cutoff:
                                    schedule_timer(next_decision, TimerKind.DECISION)
            elif timers or quotes or trades:
                # Before quote_start this is a no-op; after cutoff it keeps the
                # invariant that no passive order survives accidentally.
                local = timestamp.astimezone(self.config.session.zone)
                cutoff, _ = self._session_times(local.date())
                if timestamp >= cutoff:
                    self.order_manager.reconcile([], timestamp, lambda _i, _o: False)

            self._record_equity(timestamp)
            previous_timestamp = timestamp

        result = BacktestResult(
            summary=self._summary(),
            fills=list(self.order_manager.fills),
            orders=list(self.order_manager.orders.values()),
            equity_curve=list(self.equity_curve),
            sessions=list(self.sessions),
        )
        return result

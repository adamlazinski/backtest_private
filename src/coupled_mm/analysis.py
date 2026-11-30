from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from .config import BacktestConfig
from .domain import FillKind, ZERO

if TYPE_CHECKING:
    from .engine import BacktestResult


def _ratio(numerator: Decimal, denominator: Decimal) -> Decimal | None:
    return None if denominator == ZERO else numerator / denominator


def analyze_backtest(result: BacktestResult, config: BacktestConfig) -> dict[str, object]:
    """Create a compact, decision-oriented report from an audited replay.

    The function intentionally suppresses profitability ratios for incomplete
    exits. Diagnostic marks remain in ``summary.json``, but they are not
    presented as realised backtest performance.
    """

    pair = config.pair
    by_contract: dict[str, dict[str, object]] = {
        contract_id: {
            "market": instrument.market,
            "delivery_start": instrument.delivery_start,
            "delivery_end": instrument.delivery_end,
            "price_unit": instrument.price_unit,
            "mwh_per_lot": instrument.mwh_per_lot,
            "orders_submitted": 0,
            "quoted_mwh": ZERO,
            "maker_fills": 0,
            "maker_fill_mwh": ZERO,
            "exit_fill_mwh": ZERO,
            "maker_buy_mwh": ZERO,
            "maker_sell_mwh": ZERO,
            "pnl": result.summary["pnl_by_contract"][contract_id],
            "quote_quality": result.summary["execution_by_contract"][contract_id],
        }
        for contract_id, instrument in config.instruments.items()
    }
    for order in result.orders:
        item = by_contract[order.contract_id]
        multiplier = config.instruments[order.contract_id].mwh_per_lot
        item["orders_submitted"] = int(item["orders_submitted"]) + 1
        item["quoted_mwh"] = Decimal(item["quoted_mwh"]) + order.quantity * multiplier

    for fill in result.fills:
        item = by_contract[fill.contract_id]
        mwh = fill.quantity * config.instruments[fill.contract_id].mwh_per_lot
        if fill.kind is FillKind.MAKER:
            item["maker_fills"] = int(item["maker_fills"]) + 1
            item["maker_fill_mwh"] = Decimal(item["maker_fill_mwh"]) + mwh
            if fill.side.value == "bid":
                item["maker_buy_mwh"] = Decimal(item["maker_buy_mwh"]) + mwh
            else:
                item["maker_sell_mwh"] = Decimal(item["maker_sell_mwh"]) + mwh
        else:
            item["exit_fill_mwh"] = Decimal(item["exit_fill_mwh"]) + mwh

    for item in by_contract.values():
        item["maker_fill_to_quoted_ratio"] = _ratio(
            Decimal(item["maker_fill_mwh"]), Decimal(item["quoted_mwh"])
        )

    sessions = []
    incomplete = []
    for session in result.sessions:
        item = {
            "local_date": session.local_date,
            "exit_timestamp": session.exit_timestamp,
            "status": session.status,
            "actual_relation_value": session.actual_relation_value,
            "target_relation_value": session.target_relation_value,
            "relation_error": session.relation_error,
            "message": session.message,
            "net_pnl": session.net_pnl,
            "fees": session.fees,
            "maker_execution_edge": session.maker_execution_edge,
            "exit_execution_edge": session.exit_execution_edge,
            "common_mtm_pnl": session.common_mtm_pnl,
            "spread_mtm_pnl": session.spread_mtm_pnl,
            "pnl_identity_error": session.pnl_identity_error,
            "pnl_by_contract": session.pnl_by_contract,
        }
        sessions.append(item)
        if session.status != "complete":
            incomplete.append(item)

    net_pnl = result.summary["net_pnl"]
    turnover = result.summary["turnover_mwh"]
    warnings: list[str] = []
    if incomplete:
        warnings.append("At least one scheduled exit is incomplete; realised PnL ratios are null.")
    if config.execution.fill_model == "quote_through":
        warnings.append("quote_through is less realistic than trade_queue for passive fills.")
    if config.execution.queue_fraction in {ZERO, Decimal("1")}:
        warnings.append("queue_fraction is an execution assumption; run a sensitivity range.")
    if config.execution.taker_fee_per_mwh == ZERO and config.execution.taker_fee_rate == ZERO:
        warnings.append("Taker fees are zero in this run; set venue costs before interpreting PnL.")

    return {
        "status": result.summary["status"],
        "relation": {
            "name": pair.relation_name,
            "formula": (
                f"({pair.coefficient_a}) * {pair.leg_a} + "
                f"({pair.coefficient_b}) * {pair.leg_b}"
            ),
            "target_relation_value": pair.target_relation_value,
            "leg_a": pair.leg_a,
            "leg_b": pair.leg_b,
        },
        "pnl": {
            "realised_net_pnl": net_pnl,
            "turnover_mwh": turnover,
            "realised_pnl_per_turnover_mwh": (
                _ratio(Decimal(net_pnl), Decimal(turnover)) if net_pnl is not None else None
            ),
            "fees": result.summary["fees"],
            "maker_fees": result.summary["maker_fees"],
            "exit_fees": result.summary["exit_fees"],
            "execution_edge": result.summary["execution_edge"],
            "maker_execution_edge": result.summary["maker_execution_edge"],
            "exit_execution_edge": result.summary["exit_execution_edge"],
            "forced_exit_edge": result.summary["forced_exit_edge"],
            "common_mtm_pnl": result.summary["common_mtm_pnl"],
            "spread_mtm_pnl": result.summary["spread_mtm_pnl"],
            "pnl_identity_error": result.summary["pnl_identity_error"],
            "max_drawdown_liquidation": result.summary["max_drawdown_liquidation"],
        },
        "execution": {
            "fill_model": config.execution.fill_model,
            "queue_fraction": config.execution.queue_fraction,
            "orders_submitted": result.summary["orders_submitted"],
            "maker_fills": result.summary["maker_fills"],
            "exit_fills": result.summary["exit_fills"],
            "post_only_rejects": result.summary["post_only_rejects"],
            "risk_rejects": result.summary["risk_rejects"],
            "cancel_requests": result.summary["cancel_requests"],
            "replace_requests": result.summary["replace_requests"],
            "pair_quote_uptime": result.summary["pair_quote_uptime"],
        },
        "by_contract": by_contract,
        "sessions": sessions,
        "incomplete_sessions": incomplete,
        "warnings": warnings,
    }

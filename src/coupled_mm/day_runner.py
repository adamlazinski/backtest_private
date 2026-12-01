"""Run the coupled strategy independently for every adjacent delivery pair in a day."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .analysis import analyze_backtest
from .config import BacktestConfig, PairConfig, SessionConfig, load_config
from .data import load_quotes, load_trades
from .domain import Instrument
from .engine import BacktestEngine, _jsonable


def _contract_id(value: object) -> str:
    if value is None:
        raise ValueError("delivery_start cannot be null")
    result = str(value).strip()
    if not result:
        raise ValueError("delivery_start cannot be empty")
    return result


def discover_delivery_contracts(path: str | Path, column: str) -> list[str]:
    """Return unique delivery starts in source order without loading market rows."""

    source = Path(path)
    if source.suffix.lower() not in {".parquet", ".pq"}:
        raise ValueError("day runner requires a .parquet or .pq quotes input")
    try:
        import pyarrow.parquet as pq
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("day runner requires pyarrow") from exc
    parquet = pq.ParquetFile(source)
    if column not in parquet.schema_arrow.names:
        raise ValueError(f"{source}: missing delivery-start column {column!r}")
    values: set[str] = set()
    for batch in parquet.iter_batches(columns=[column], batch_size=65_536):
        values.update(_contract_id(value) for value in batch.column(0).to_pylist())
    if not values:
        raise ValueError(f"{source}: no delivery_start values found")
    return sorted(values)


def _delivery_datetime(contract_id: str, zone: ZoneInfo) -> datetime:
    value = contract_id[:-1] + "+00:00" if contract_id.endswith("Z") else contract_id
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(
            f"delivery_start {contract_id!r} is not an ISO-8601 datetime"
        ) from exc
    # Delivery schedules are commonly supplied as local market times.  The
    # runner makes that convention explicit instead of silently treating a
    # naive time as UTC.
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=zone)
    return parsed.astimezone(zone)


def _instrument(template: Instrument, contract_id: str) -> Instrument:
    return Instrument(
        contract_id=contract_id,
        tick_size=template.tick_size,
        lot_size=template.lot_size,
        mwh_per_lot=template.mwh_per_lot,
        allow_negative_price=template.allow_negative_price,
        market=template.market,
        delivery_start=contract_id,
        price_unit=template.price_unit,
    )


def _pair_config(
    base: BacktestConfig,
    leg_a: str,
    leg_b: str,
    quote_start: datetime,
    exit_time: datetime,
) -> BacktestConfig:
    if quote_start.date() != exit_time.date():
        raise ValueError(
            "quote start and exit must be on the same local date; use a smaller quote lead"
        )
    template = next(iter(base.instruments.values()))
    pair = PairConfig(
        leg_a=leg_a,
        leg_b=leg_b,
        target_spread_b_minus_a=base.pair.target_relation_value,
        coefficient_a=base.pair.coefficient_a,
        coefficient_b=base.pair.coefficient_b,
        relation_name=f"{base.pair.relation_name}:{leg_b}_minus_{leg_a}",
    )
    session = SessionConfig(
        timezone=base.session.timezone,
        quote_start=quote_start.timetz().replace(tzinfo=None),
        signal_start=quote_start.timetz().replace(tzinfo=None),
        exit_time=exit_time.timetz().replace(tzinfo=None),
        cancel_before_exit_ms=base.session.cancel_before_exit_ms,
        max_quote_age_ms=base.session.max_quote_age_ms,
    )
    return BacktestConfig(
        pair=pair,
        instruments={
            leg_a: _instrument(template, leg_a),
            leg_b: _instrument(template, leg_b),
        },
        session=session,
        strategy=base.strategy,
        risk=base.risk,
        execution=base.execution,
        data=base.data,
    )


def _output_name(delivery_a: datetime, delivery_b: datetime) -> str:
    def stamp(value: datetime) -> str:
        return value.strftime("%Y%m%dT%H%M%S%z")

    return f"{stamp(delivery_a)}__{stamp(delivery_b)}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run independent 30-minute coupled-MM backtests for all adjacent deliveries."
    )
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--quotes", required=True, type=Path)
    parser.add_argument("--trades", type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--delivery-start-column", default="delivery_start")
    parser.add_argument("--pair-interval-minutes", type=int, default=30)
    parser.add_argument("--quote-lead-minutes", type=int, default=180)
    parser.add_argument("--exit-lead-minutes", type=int, default=15)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.pair_interval_minutes <= 0 or args.quote_lead_minutes <= args.exit_lead_minutes:
        raise SystemExit("pair interval must be positive and quote lead must exceed exit lead")
    base = load_config(args.config)
    if base.execution.fill_model == "trade_queue" and args.trades is None:
        raise SystemExit("fill_model=trade_queue requires --trades")

    contract_ids = discover_delivery_contracts(args.quotes, args.delivery_start_column)
    template = next(iter(base.instruments.values()))
    all_instruments = {
        contract_id: _instrument(template, contract_id) for contract_id in contract_ids
    }
    quote_mapping = dict(base.data.quote_columns)
    quote_mapping["contract_id"] = args.delivery_start_column
    trade_mapping = dict(base.data.trade_columns)
    trade_mapping["contract_id"] = args.delivery_start_column
    quotes = load_quotes(args.quotes, all_instruments, column_mapping=quote_mapping)
    trades = (
        []
        if args.trades is None
        else load_trades(args.trades, all_instruments, column_mapping=trade_mapping)
    )

    zone = ZoneInfo(base.session.timezone)
    deliveries = {
        contract_id: _delivery_datetime(contract_id, zone) for contract_id in contract_ids
    }
    by_start = {timestamp: contract_id for contract_id, timestamp in deliveries.items()}
    if len(by_start) != len(deliveries):
        raise SystemExit("delivery_start values must uniquely identify contracts")
    quotes_by_contract: dict[str, list] = defaultdict(list)
    trades_by_contract: dict[str, list] = defaultdict(list)
    for quote in quotes:
        quotes_by_contract[quote.contract_id].append(quote)
    for trade in trades:
        trades_by_contract[trade.contract_id].append(trade)

    interval = timedelta(minutes=args.pair_interval_minutes)
    quote_lead = timedelta(minutes=args.quote_lead_minutes)
    exit_lead = timedelta(minutes=args.exit_lead_minutes)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    reports: list[dict[str, object]] = []
    for delivery_a, leg_a in sorted(by_start.items()):
        delivery_b = delivery_a + interval
        leg_b = by_start.get(delivery_b)
        if leg_b is None:
            continue
        quote_start = delivery_a - quote_lead
        exit_time = delivery_a - exit_lead
        try:
            config = _pair_config(base, leg_a, leg_b, quote_start, exit_time)
        except ValueError as exc:
            reports.append(
                {"leg_a": leg_a, "leg_b": leg_b, "status": "skipped", "message": str(exc)}
            )
            continue
        pair_events = (
            [*quotes_by_contract[leg_a], *quotes_by_contract[leg_b]]
            + [*trades_by_contract[leg_a], *trades_by_contract[leg_b]]
        )
        events = [event for event in pair_events if quote_start <= event.timestamp <= exit_time]
        if not events:
            reports.append(
                {
                    "leg_a": leg_a,
                    "leg_b": leg_b,
                    "status": "skipped",
                    "message": "no quotes or trades in the configured session window",
                }
            )
            continue
        result = BacktestEngine(config).run(events)
        destination = args.output_dir / "pairs" / _output_name(delivery_a, delivery_b)
        result.write(destination)
        with (destination / "analysis.json").open("w", encoding="utf-8") as handle:
            json.dump(
                _jsonable(analyze_backtest(result, config)),
                handle,
                indent=2,
                ensure_ascii=False,
            )
            handle.write("\n")
        with (destination / "effective_config.json").open("w", encoding="utf-8") as handle:
            json.dump(_jsonable(asdict(config)), handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        reports.append(
            {
                "leg_a": leg_a,
                "leg_b": leg_b,
                "delivery_start_a": delivery_a.isoformat(),
                "delivery_start_b": delivery_b.isoformat(),
                "quote_start": quote_start.isoformat(),
                "exit_time": exit_time.isoformat(),
                "records": len(events),
                "status": result.summary["status"],
                "net_pnl": result.summary["net_pnl"],
                "output_dir": str(destination),
            }
        )

    summary = {
        "delivery_start_column": args.delivery_start_column,
        "discovered_contracts": len(contract_ids),
        "pair_interval_minutes": args.pair_interval_minutes,
        "quote_lead_minutes": args.quote_lead_minutes,
        "exit_lead_minutes": args.exit_lead_minutes,
        "pairs": reports,
    }
    with (args.output_dir / "day_summary.json").open("w", encoding="utf-8") as handle:
        json.dump(_jsonable(summary), handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    print(json.dumps(_jsonable(summary), indent=2, ensure_ascii=False))
    return 0 if reports and all(item["status"] == "complete" for item in reports) else 2


if __name__ == "__main__":
    raise SystemExit(main())

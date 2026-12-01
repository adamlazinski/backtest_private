from __future__ import annotations

import csv
import json
from collections.abc import Iterator, Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable

from .domain import AggressorSide, BookQuote, Instrument, Trade, decimal


_QUOTE_FIELD_NAMES = (
    "timestamp",
    "contract_id",
    "bid_price",
    "bid_size",
    "ask_price",
    "ask_size",
)
_TRADE_FIELD_NAMES = ("timestamp", "contract_id", "price", "size", "aggressor_side")
QUOTE_COLUMNS = frozenset(_QUOTE_FIELD_NAMES)
TRADE_COLUMNS = frozenset(_TRADE_FIELD_NAMES)
_PARQUET_SUFFIXES = {".parquet", ".pq"}
_PARQUET_INDEX_SENTINEL = "__index__"


def _default_mapping(columns: tuple[str, ...]) -> dict[str, str]:
    return {field_name: field_name for field_name in columns}


def _normalise_mapping(
    mapping: Mapping[str, str] | None,
    required: frozenset[str],
    label: str,
) -> dict[str, str]:
    defaults = _QUOTE_FIELD_NAMES if required == QUOTE_COLUMNS else _TRADE_FIELD_NAMES
    selected = _default_mapping(defaults) if mapping is None else dict(mapping)
    if set(selected) != required:
        missing = sorted(required - set(selected))
        unknown = sorted(set(selected) - required)
        raise ValueError(
            f"{label} mapping must cover exactly canonical fields; "
            f"missing={missing}, unknown={unknown}"
        )
    if any(not isinstance(value, str) or not value.strip() for value in selected.values()):
        raise ValueError(f"{label} mapping values must be non-empty strings")
    if len(set(selected.values())) != len(selected):
        raise ValueError(f"{label} mapping values must be unique")
    return selected


def parse_timestamp(raw: object) -> datetime:
    """Parse a timestamp from CSV text or a timezone-aware Parquet value."""

    if isinstance(raw, datetime):
        timestamp = raw
    else:
        if raw is None:
            raise ValueError("timestamp cannot be null")
        value = str(raw).strip()
        if not value:
            raise ValueError("timestamp cannot be empty")
        if value.endswith("Z"):
            value = value[:-1] + "+00:00"
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"invalid ISO-8601 timestamp: {raw!r}") from exc
    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        raise ValueError(
            f"timestamp {raw!r} has no UTC offset; provide e.g. +01:00 or Z to avoid DST ambiguity"
        )
    return timestamp


def _required_text(value: object, field: str, row_number: int) -> str:
    if value is None:
        raise ValueError(f"row {row_number}: {field} cannot be null")
    text = str(value).strip()
    if not text:
        raise ValueError(f"row {row_number}: {field} cannot be empty")
    return text


def _number(value: object, field: str, row_number: int) -> Decimal:
    if value is None:
        raise ValueError(f"row {row_number}: {field} cannot be null")
    try:
        parsed = decimal(value)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"row {row_number}: invalid {field}={value!r}") from exc
    if not parsed.is_finite():
        raise ValueError(f"row {row_number}: {field} must be finite")
    return parsed


def _sequence(row: Mapping[str, object], row_number: int) -> int:
    raw = row.get("sequence")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return row_number
    parsed = _number(raw, "sequence", row_number)
    if parsed != parsed.to_integral_value() or parsed < 0:
        raise ValueError(f"row {row_number}: sequence must be a non-negative integer")
    return int(parsed)


def _validate_price(price: Decimal, instrument: Instrument, label: str, row_number: int) -> None:
    if not instrument.allow_negative_price and price < 0:
        raise ValueError(f"row {row_number}: {label} cannot be negative")
    if price % instrument.tick_size != 0:
        raise ValueError(
            f"row {row_number}: {label}={price} is off the {instrument.tick_size} tick grid"
        )


def _validate_ordering(events: Iterable[BookQuote | Trade], path: Path) -> None:
    previous_timestamp: datetime | None = None
    previous_sequence: dict[str, int] = {}
    seen_sequences: set[tuple[str, int]] = set()
    for event in events:
        if previous_timestamp is not None and event.timestamp < previous_timestamp:
            raise ValueError(f"{path}: rows are not sorted by timestamp")
        previous_timestamp = event.timestamp
        prior = previous_sequence.get(event.contract_id)
        if prior is not None and event.sequence <= prior:
            raise ValueError(
                f"{path}: sequence must increase within contract {event.contract_id!r}"
            )
        previous_sequence[event.contract_id] = event.sequence
        key = (event.contract_id, event.sequence)
        if key in seen_sequences:
            raise ValueError(f"{path}: duplicate contract/sequence key {key}")
        seen_sequences.add(key)


def _source_columns(mapping: Mapping[str, str]) -> list[str]:
    optional = ["sequence", "trade_id"]
    return list(dict.fromkeys([*mapping.values(), *optional]))


def _parquet_index_column(parquet: object, names: set[str], path: Path) -> str:
    """Return the physical column used for a pandas Parquet index.

    pandas serialises a datetime index as a normal Parquet column (usually
    ``__index_level_0__``) and stores its logical role in schema metadata.  The
    backtester accepts ``"__index__"`` as an explicit mapping and also falls
    back to this metadata when a requested timestamp column is absent.
    """

    metadata = getattr(getattr(parquet, "schema_arrow", None), "metadata", None) or {}
    raw = metadata.get(b"pandas")
    if raw is not None:
        try:
            index_columns = json.loads(raw.decode("utf-8")).get("index_columns", [])
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"{path}: invalid pandas Parquet metadata: {exc}") from exc
        physical = [column for column in index_columns if isinstance(column, str)]
        if len(physical) == 1 and physical[0] in names:
            return physical[0]
    if "__index_level_0__" in names:
        return "__index_level_0__"
    raise ValueError(
        f"{path}: timestamp maps to {_PARQUET_INDEX_SENTINEL!r}, but the Parquet file "
        "does not expose one physical pandas index column"
    )


def _resolve_parquet_mapping(
    parquet: object,
    mapping: Mapping[str, str],
    path: Path,
) -> dict[str, str]:
    names = set(parquet.schema_arrow.names)
    resolved = dict(mapping)
    timestamp_source = resolved["timestamp"]
    if timestamp_source == _PARQUET_INDEX_SENTINEL:
        resolved["timestamp"] = _parquet_index_column(parquet, names, path)
    elif timestamp_source not in names:
        # A DataFrame saved with ``to_parquet`` often has no literal
        # ``timestamp`` column: its DatetimeIndex is the timestamp instead.
        try:
            resolved["timestamp"] = _parquet_index_column(parquet, names, path)
        except ValueError:
            pass
    return resolved


def _iter_csv_rows(
    path: Path,
    mapping: Mapping[str, str],
) -> Iterator[tuple[int, dict[str, object]]]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        present = set(reader.fieldnames or [])
        missing = sorted(set(mapping.values()) - present)
        if missing:
            raise ValueError(f"{path}: missing columns {missing}")
        for row_number, row in enumerate(reader, start=2):
            canonical = {name: row[source] for name, source in mapping.items()}
            canonical["sequence"] = row.get("sequence")
            canonical["trade_id"] = row.get("trade_id")
            yield row_number, canonical


def _iter_parquet_rows(
    path: Path,
    mapping: Mapping[str, str],
) -> Iterator[tuple[int, dict[str, object]]]:
    try:
        import pyarrow.parquet as pq
    except ImportError as exc:  # pragma: no cover - exercised where dependency is absent
        raise RuntimeError(
            "reading Parquet requires pyarrow; install the project runtime dependencies"
        ) from exc

    try:
        parquet = pq.ParquetFile(path)
    except Exception as exc:
        raise ValueError(f"{path}: cannot open a Parquet file: {exc}") from exc
    names = set(parquet.schema_arrow.names)
    resolved_mapping = _resolve_parquet_mapping(parquet, mapping, path)
    missing = sorted(set(resolved_mapping.values()) - names)
    if missing:
        raise ValueError(f"{path}: missing columns {missing}")
    columns = [name for name in _source_columns(resolved_mapping) if name in names]
    row_number = 1
    try:
        for batch in parquet.iter_batches(columns=columns, batch_size=65_536):
            for row in batch.to_pylist():
                row_number += 1
                canonical = {name: row[source] for name, source in resolved_mapping.items()}
                canonical["sequence"] = row.get("sequence")
                canonical["trade_id"] = row.get("trade_id")
                yield row_number, canonical
    except Exception as exc:
        if isinstance(exc, ValueError):
            raise
        raise ValueError(f"{path}: cannot read Parquet rows: {exc}") from exc


def _iter_rows(
    path: str | Path,
    mapping: Mapping[str, str] | None,
    required: frozenset[str],
    label: str,
) -> Iterator[tuple[int, dict[str, object]]]:
    source_path = Path(path)
    if not source_path.exists() or not source_path.is_file():
        raise FileNotFoundError(f"{label} input does not exist or is not a file: {source_path}")
    selected = _normalise_mapping(mapping, required, label)
    if source_path.suffix.lower() == ".csv":
        yield from _iter_csv_rows(source_path, selected)
        return
    if source_path.suffix.lower() in _PARQUET_SUFFIXES:
        yield from _iter_parquet_rows(source_path, selected)
        return
    raise ValueError(f"{source_path}: unsupported {label} format; use .csv, .parquet, or .pq")


def load_quotes(
    path: str | Path,
    instruments: Mapping[str, Instrument],
    *,
    column_mapping: Mapping[str, str] | None = None,
) -> list[BookQuote]:
    """Load validated L1 snapshots from canonical CSV or mapped Parquet columns."""

    source_path = Path(path)
    events: list[BookQuote] = []
    for row_number, row in _iter_rows(path, column_mapping, QUOTE_COLUMNS, "quote"):
        try:
            contract_id = _required_text(row["contract_id"], "contract_id", row_number)
            if contract_id not in instruments:
                raise ValueError(f"row {row_number}: unknown contract_id {contract_id!r}")
            instrument = instruments[contract_id]
            bid = _number(row["bid_price"], "bid_price", row_number)
            ask = _number(row["ask_price"], "ask_price", row_number)
            _validate_price(bid, instrument, "bid_price", row_number)
            _validate_price(ask, instrument, "ask_price", row_number)
            event = BookQuote(
                timestamp=parse_timestamp(row["timestamp"]),
                contract_id=contract_id,
                bid_price=bid,
                ask_price=ask,
                bid_size=_number(row["bid_size"], "bid_size", row_number),
                ask_size=_number(row["ask_size"], "ask_size", row_number),
                sequence=_sequence(row, row_number),
                source_row=row_number,
            )
        except (ValueError, ArithmeticError) as exc:
            raise ValueError(f"{source_path}: invalid quote row {row_number}: {exc}") from exc
        events.append(event)
    _validate_ordering(events, source_path)
    return events


def load_trades(
    path: str | Path,
    instruments: Mapping[str, Instrument],
    *,
    column_mapping: Mapping[str, str] | None = None,
) -> list[Trade]:
    """Load validated aggressor-signed trades from canonical CSV or Parquet."""

    source_path = Path(path)
    events: list[Trade] = []
    seen_trade_ids: set[str] = set()
    for row_number, row in _iter_rows(path, column_mapping, TRADE_COLUMNS, "trade"):
        try:
            trade_id = "" if row.get("trade_id") is None else str(row["trade_id"]).strip()
            if trade_id:
                if trade_id in seen_trade_ids:
                    raise ValueError(f"duplicate trade_id {trade_id!r}")
                seen_trade_ids.add(trade_id)
            contract_id = _required_text(row["contract_id"], "contract_id", row_number)
            if contract_id not in instruments:
                raise ValueError(f"row {row_number}: unknown contract_id {contract_id!r}")
            instrument = instruments[contract_id]
            price = _number(row["price"], "price", row_number)
            _validate_price(price, instrument, "price", row_number)
            side_raw = _required_text(row["aggressor_side"], "aggressor_side", row_number).lower()
            try:
                side = AggressorSide(side_raw)
            except ValueError as exc:
                raise ValueError("aggressor_side must be exactly 'buy' or 'sell'") from exc
            event = Trade(
                timestamp=parse_timestamp(row["timestamp"]),
                contract_id=contract_id,
                price=price,
                size=_number(row["size"], "size", row_number),
                aggressor_side=side,
                sequence=_sequence(row, row_number),
                source_row=row_number,
            )
        except (ValueError, ArithmeticError) as exc:
            raise ValueError(f"{source_path}: invalid trade row {row_number}: {exc}") from exc
        events.append(event)
    _validate_ordering(events, source_path)
    return events

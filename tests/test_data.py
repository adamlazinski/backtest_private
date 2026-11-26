from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from coupled_mm.data import load_quotes, load_trades, parse_timestamp
from coupled_mm.domain import Instrument


def _instruments() -> dict[str, Instrument]:
    return {"A": Instrument("A", tick_size=Decimal("0.5"))}


def _write_quotes(tmp_path: Path, row: str) -> Path:
    path = tmp_path / "quotes.csv"
    path.write_text(
        "timestamp,contract_id,bid_price,bid_size,ask_price,ask_size\n" + row + "\n",
        encoding="utf-8",
    )
    return path


def test_timestamp_requires_an_explicit_utc_offset() -> None:
    timestamp = parse_timestamp("2026-01-15T11:42:03.125000+01:00")

    assert timestamp.utcoffset() == timedelta(hours=1)
    assert parse_timestamp("2026-01-15T10:42:03.125000Z").utcoffset() == timedelta(0)
    with pytest.raises(ValueError, match="has no UTC offset"):
        parse_timestamp("2026-01-15T11:42:03.125000")


def test_load_quotes_preserves_offset_aware_timestamp(tmp_path: Path) -> None:
    path = _write_quotes(
        tmp_path,
        "2026-01-15T11:42:03.125000+01:00,A,99.5,8,100.0,10",
    )

    quote = load_quotes(path, _instruments())[0]

    assert quote.timestamp.utcoffset() == timedelta(hours=1)
    assert quote.bid_price == Decimal("99.5")


def test_off_grid_quote_is_rejected(tmp_path: Path) -> None:
    path = _write_quotes(
        tmp_path,
        "2026-01-15T11:42:03+01:00,A,99.25,8,100.0,10",
    )

    with pytest.raises(ValueError, match="off the 0.5 tick grid"):
        load_quotes(path, _instruments())


def test_crossed_book_is_rejected(tmp_path: Path) -> None:
    path = _write_quotes(
        tmp_path,
        "2026-01-15T11:42:03+01:00,A,100.0,8,99.5,10",
    )

    with pytest.raises(ValueError, match="ask_price > bid_price"):
        load_quotes(path, _instruments())


def test_sequence_is_validated_per_contract_not_globally(tmp_path: Path) -> None:
    path = tmp_path / "quotes.csv"
    path.write_text(
        "timestamp,contract_id,bid_price,bid_size,ask_price,ask_size,sequence\n"
        "2026-01-15T11:00:00+01:00,A,99.5,8,100.0,10,100\n"
        "2026-01-15T11:00:00+01:00,B,99.5,8,100.0,10,1\n",
        encoding="utf-8",
    )
    instruments = {
        "A": Instrument("A", tick_size=Decimal("0.5")),
        "B": Instrument("B", tick_size=Decimal("0.5")),
    }

    assert len(load_quotes(path, instruments)) == 2


def test_duplicate_trade_id_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "trades.csv"
    path.write_text(
        "timestamp,contract_id,price,size,aggressor_side,trade_id,sequence\n"
        "2026-01-15T11:00:00+01:00,A,99.5,1,SELL,T1,1\n"
        "2026-01-15T11:00:01+01:00,A,99.5,1,SELL,T1,2\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="duplicate trade_id"):
        load_trades(path, _instruments())


def test_parquet_loaders_accept_mapped_provider_columns(tmp_path: Path) -> None:
    pyarrow = pytest.importorskip("pyarrow")
    parquet = pytest.importorskip("pyarrow.parquet")
    quotes_path = tmp_path / "books.parquet"
    trades_path = tmp_path / "prints.pq"
    timestamp = parse_timestamp("2026-01-15T11:42:03.125000+01:00")
    parquet.write_table(
        pyarrow.table(
            {
                "event_time": [timestamp],
                "instrument": ["A"],
                "best_bid": ["99.5"],
                "best_bid_size": ["8"],
                "best_ask": ["100.0"],
                "best_ask_size": ["10"],
                "sequence": [7],
            }
        ),
        quotes_path,
    )
    parquet.write_table(
        pyarrow.table(
            {
                "event_time": [timestamp],
                "instrument": ["A"],
                "trade_price": ["99.5"],
                "trade_size": ["1"],
                "side": ["SELL"],
                "trade_id": ["provider-7"],
                "sequence": [8],
            }
        ),
        trades_path,
    )
    quote_mapping = {
        "timestamp": "event_time",
        "contract_id": "instrument",
        "bid_price": "best_bid",
        "bid_size": "best_bid_size",
        "ask_price": "best_ask",
        "ask_size": "best_ask_size",
    }
    trade_mapping = {
        "timestamp": "event_time",
        "contract_id": "instrument",
        "price": "trade_price",
        "size": "trade_size",
        "aggressor_side": "side",
    }

    quote = load_quotes(quotes_path, _instruments(), column_mapping=quote_mapping)[0]
    trade = load_trades(trades_path, _instruments(), column_mapping=trade_mapping)[0]

    assert quote.timestamp == timestamp
    assert quote.sequence == 7
    assert quote.bid_price == Decimal("99.5")
    assert trade.timestamp == timestamp
    assert trade.sequence == 8
    assert trade.aggressor_side.value == "sell"


def test_parquet_missing_mapped_column_is_a_clear_error(tmp_path: Path) -> None:
    pyarrow = pytest.importorskip("pyarrow")
    parquet = pytest.importorskip("pyarrow.parquet")
    path = tmp_path / "books.parquet"
    parquet.write_table(pyarrow.table({"timestamp": []}), path)

    with pytest.raises(ValueError, match="missing columns"):
        load_quotes(path, _instruments())

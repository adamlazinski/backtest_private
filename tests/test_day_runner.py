import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coupled_mm.day_runner import main


ROOT = Path(__file__).resolve().parents[1]


def _pandas_index_table(pyarrow, values: list[object], **columns: list[object]):
    table = pyarrow.table({"__index_level_0__": values, **columns})
    return table.replace_schema_metadata(
        {b"pandas": json.dumps({"index_columns": ["__index_level_0__"]}).encode("utf-8")}
    )


def test_day_runner_discovers_adjacent_deliveries_and_uses_datetime_index(tmp_path: Path) -> None:
    pyarrow = pytest.importorskip("pyarrow")
    parquet = pytest.importorskip("pyarrow.parquet")
    config = json.loads((ROOT / "configs/example.json").read_text())
    config["data"] = {
        "quote_columns": {
            "timestamp": "__index__",
            "contract_id": "ignored_by_day_runner",
            "bid_price": "bid_px_1",
            "bid_size": "bid_qty_1",
            "ask_price": "ask_px_1",
            "ask_size": "ask_qty_1",
        },
        "trade_columns": {
            "timestamp": "__index__",
            "contract_id": "ignored_by_day_runner",
            "price": "trade_price",
            "size": "trade_qty",
            "aggressor_side": "side",
        },
    }
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    quotes_path = tmp_path / "books.parquet"
    trades_path = tmp_path / "trades.parquet"
    starts = ["2026-01-15T12:00:00+01:00", "2026-01-15T12:30:00+01:00"]
    first = datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc)
    final = datetime(2026, 1, 15, 10, 44, 59, 900_000, tzinfo=timezone.utc)
    parquet.write_table(
        _pandas_index_table(
            pyarrow,
            [first, first, final, final],
            delivery_start=[starts[0], starts[1], starts[0], starts[1]],
            bid_px_1=["99.5", "99.5", "103.0", "98.0"],
            bid_qty_1=["10", "10", "10", "10"],
            ask_px_1=["100.5", "100.5", "104.0", "99.0"],
            ask_qty_1=["10", "10", "10", "10"],
            sequence=[1, 1, 2, 2],
        ),
        quotes_path,
    )
    parquet.write_table(
        _pandas_index_table(
            pyarrow,
            [],
            delivery_start=[],
            trade_price=[],
            trade_qty=[],
            side=[],
        ),
        trades_path,
    )

    output_dir = tmp_path / "output"
    assert main(
        [
            "--config",
            str(config_path),
            "--quotes",
            str(quotes_path),
            "--trades",
            str(trades_path),
            "--output-dir",
            str(output_dir),
        ]
    ) == 0

    summary = json.loads((output_dir / "day_summary.json").read_text())
    assert summary["discovered_contracts"] == 2
    assert len(summary["pairs"]) == 1
    assert summary["pairs"][0]["status"] == "complete"
    assert summary["pairs"][0]["quote_start"] == "2026-01-15T09:00:00+01:00"
    assert summary["pairs"][0]["exit_time"] == "2026-01-15T11:45:00+01:00"
    pair_summary = (
        output_dir
        / "pairs"
        / "20260115T120000+0100__20260115T123000+0100"
        / "summary.json"
    )
    assert pair_summary.exists()

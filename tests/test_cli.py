import json
from pathlib import Path

from coupled_mm.cli import main


ROOT = Path(__file__).resolve().parents[1]


def test_example_cli_is_reproducible_and_writes_auditable_outputs(tmp_path: Path) -> None:
    args = [
        "--config",
        str(ROOT / "configs/example.json"),
        "--quotes",
        str(ROOT / "examples/data/quotes.csv"),
        "--trades",
        str(ROOT / "examples/data/trades.csv"),
        "--output-dir",
        str(tmp_path),
    ]

    assert main(args) == 0
    first = json.loads((tmp_path / "summary.json").read_text())
    assert first["status"] == "complete"
    assert first["net_pnl"] == 4.0
    assert first["pnl_identity_error"] == 0.0
    assert first["end_positions"] == {"POWER_1200": 0.0, "POWER_1230": 0.0}
    assert first["maker_execution_edge"] == 0.0
    assert first["exit_execution_edge"] == -1.0
    assert first["forced_exit_edge"] == first["exit_execution_edge"]
    assert first["pnl_by_contract"]["POWER_1200"]["net_pnl"] == 3.0
    assert first["pnl_by_contract"]["POWER_1230"]["net_pnl"] == 1.0
    assert sum(item["net_pnl"] for item in first["pnl_by_contract"].values()) == 4.0
    assert {path.name for path in tmp_path.iterdir()} == {
        "effective_config.json",
        "analysis.json",
        "equity.csv",
        "fills.csv",
        "manifest.json",
        "orders.csv",
        "sessions.json",
        "summary.json",
    }
    analysis = json.loads((tmp_path / "analysis.json").read_text())
    assert analysis["relation"]["name"] == "power_1230_minus_power_1200"
    assert analysis["pnl"]["realised_net_pnl"] == 4.0
    assert analysis["pnl"]["maker_execution_edge"] == 0.0
    assert analysis["pnl"]["exit_execution_edge"] == -1.0
    assert analysis["by_contract"]["POWER_1200"]["pnl"]["net_pnl"] == 3.0
    assert analysis["sessions"][0]["net_pnl"] == 4.0
    assert analysis["sessions"][0]["pnl_identity_error"] == 0.0

    second_dir = tmp_path / "second"
    args[-1] = str(second_dir)
    assert main(args) == 0
    second = json.loads((second_dir / "summary.json").read_text())
    assert second == first


def test_cli_reads_mapped_parquet_feeds(tmp_path: Path) -> None:
    pyarrow = __import__("pyarrow")
    parquet = __import__("pyarrow.parquet", fromlist=["write_table"])
    config = json.loads((ROOT / "configs/example.json").read_text())
    config["data"] = {
        "quote_columns": {
            "timestamp": "event_time",
            "contract_id": "instrument",
            "bid_price": "best_bid",
            "bid_size": "best_bid_size",
            "ask_price": "best_ask",
            "ask_size": "best_ask_size",
        },
        "trade_columns": {
            "timestamp": "event_time",
            "contract_id": "instrument",
            "price": "trade_price",
            "size": "trade_size",
            "aggressor_side": "side",
        },
    }
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    quotes_path = tmp_path / "books.parquet"
    trades_path = tmp_path / "trades.parquet"
    parquet.write_table(
        pyarrow.table(
            {
                "event_time": [
                    "2026-01-15T11:00:00+01:00",
                    "2026-01-15T11:00:00+01:00",
                    "2026-01-15T11:44:59.900000+01:00",
                    "2026-01-15T11:44:59.900000+01:00",
                ],
                "instrument": [
                    "POWER_1200",
                    "POWER_1230",
                    "POWER_1200",
                    "POWER_1230",
                ],
                "best_bid": ["99.5", "99.5", "103.0", "98.0"],
                "best_bid_size": ["10", "10", "10", "10"],
                "best_ask": ["100.5", "100.5", "104.0", "99.0"],
                "best_ask_size": ["10", "10", "10", "10"],
                "sequence": [1, 1, 2, 2],
            }
        ),
        quotes_path,
    )
    parquet.write_table(
        pyarrow.table(
            {
                "event_time": [],
                "instrument": [],
                "trade_price": [],
                "trade_size": [],
                "side": [],
            }
        ),
        trades_path,
    )

    assert (
        main(
            [
                "--config",
                str(config_path),
                "--quotes",
                str(quotes_path),
                "--trades",
                str(trades_path),
                "--output-dir",
                str(tmp_path / "output"),
            ]
        )
        == 0
    )
    manifest = json.loads((tmp_path / "output" / "manifest.json").read_text())
    assert manifest["input_formats"] == {"quotes": ".parquet", "trades": ".parquet"}
    assert manifest["source_columns"]["quotes"]["timestamp"] == "event_time"

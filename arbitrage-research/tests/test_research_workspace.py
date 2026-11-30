from __future__ import annotations

from datetime import datetime, timezone
import gzip
import json
from pathlib import Path
import tempfile
import unittest

from arb_research.research.catalog import refresh_catalog, valid_id
from arb_research.research.cli import compare_runs, create_experiment
from arb_research.research.config import load_config
from arb_research.research.datasets import digest, event_index, fingerprint_files
from arb_research.research.runner import event_files, run_experiment


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def market_events(winner="UP", snapshots=True):
    start, end = 1700000000000000, 1700000300000000
    rows = [{"eventId": "def", "eventType": "MARKET_DEFINITION", "marketId": "m1", "sourceTimeUs": start,
             "payload": {"eventStartUs": start, "eventEndUs": end}}]
    if snapshots:
        for remaining in range(90, 29, -1):
            at = end - remaining * 1000000
            rows.append({"eventId": f"book-{remaining}", "eventType": "ORDERBOOK_SNAPSHOT", "marketId": "m1",
                         "sourceTimeUs": at, "receivedTimeUs": at + 1000,
                         "payload": {"outcomes": [{"outcome": "UP", "bestAsk": "0.82", "bestAskSize": "20",
                                                    "asks": [["0.82", "20"]]}]}})
    rows.append({"eventId": "settle", "eventType": "SETTLEMENT", "marketId": "m1", "sourceTimeUs": end,
                 "payload": {"winnerOutcome": winner}})
    return rows


def write_events(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def config(engine="cached_cases"):
    return {"schema_version": 1, "id": "TEST_CASE", "title": "迁移验证", "hypothesis": "固定配置可复验且不覆盖原结果",
            "engine": engine, "dataset": {"path": "events" if engine == "cached_cases" else "entries.json"},
            "baseline": "Base", "cases": [{"case_id": "Base", "outcome": "UP", "price_min": ".8", "price_max": ".85",
                                            "quantity": "10", "max_remaining_seconds": 90, "min_remaining_seconds": 30}]}


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.partition = self.root / "events/date=2026-01-01/hour=00/part-001.ndjson"
        self.config_path = self.root / "config.json"
        write_json(self.config_path, config())
        write_events(self.partition, market_events())

    def run_case(self, **kwargs):
        return run_experiment(self.root, self.config_path, **kwargs)

    def test_immutable_run_reuse_and_force_preserve_old_results(self):
        first = self.run_case()
        first_path = Path(first["path"])
        original = (first_path / "report.md").read_bytes()
        reused = self.run_case(verify_data=True)
        self.assertTrue(reused["reused"])
        self.assertEqual(reused["path"], first["path"])
        forced = self.run_case(fresh=True)
        self.assertNotEqual(forced["path"], first["path"])
        self.assertEqual(forced["counters"]["marketsEvaluated"], 0)
        self.assertEqual(forced["counters"]["cachedMarketResults"], 1)
        self.assertEqual((first_path / "report.md").read_bytes(), original)
        metrics = read_json(first_path / "metrics.json")["Base"]
        self.assertEqual(metrics["n"], 1)
        self.assertGreater(metrics["fees"], 0)
        self.assertAlmostEqual(metrics["netPnl"], 10 - metrics["spent"])
        import pyarrow.parquet as pq
        self.assertEqual(pq.read_table(first_path / "trades.parquet").num_rows, 1)

    def test_added_official_correction_invalidates_old_market_result(self):
        first = self.run_case()
        correction = self.partition.with_name("part-002.ndjson")
        write_events(correction, [market_events("DOWN")[-1]])
        second = self.run_case()
        self.assertFalse(second["counters"]["indexRebuilt"])
        self.assertEqual(second["counters"]["marketsEvaluated"], 1)
        new = read_json(Path(second["path"]) / "metrics.json")["Base"]
        self.assertEqual(new["wins"], 0)
        self.assertLess(new["netPnl"], 0)
        compared = compare_runs(Path(first["path"]), Path(second["path"]))
        self.assertFalse(compared["sameDataset"])
        self.assertIn("不能", compared["interpretation"])

    def test_rewrite_removes_old_snapshots_instead_of_retaining_phantom_fill(self):
        self.run_case()
        write_events(self.partition, market_events(snapshots=False))
        second = self.run_case()
        self.assertTrue(second["counters"]["indexRebuilt"])
        self.assertEqual(read_json(Path(second["path"]) / "metrics.json")["Base"]["n"], 0)

    def test_late_snapshots_recompute_previously_empty_result(self):
        write_events(self.partition, market_events(snapshots=False))
        first = self.run_case()
        self.assertEqual(read_json(Path(first["path"]) / "metrics.json")["Base"]["n"], 0)
        write_events(self.partition.with_name("part-002.ndjson"), market_events()[1:-1])
        second = self.run_case()
        self.assertEqual(read_json(Path(second["path"]) / "metrics.json")["Base"]["n"], 1)

    def test_data_and_code_and_configuration_all_affect_run_key(self):
        first = self.run_case()
        changed = config()
        changed["cases"][0]["quantity"] = "11"
        write_json(self.config_path, changed)
        second = self.run_case()
        self.assertNotEqual(first["runId"], second["runId"])
        from unittest.mock import patch
        from arb_research.research.runner import code_identity
        code = code_identity() | {"sourceHash": "changed-execution"}
        with patch("arb_research.research.runner.code_identity", return_value=code):
            third = self.run_case()
        self.assertEqual(third["counters"]["marketsEvaluated"], 1)

    def test_artifact_corruption_is_not_silently_reused(self):
        first = self.run_case()
        (Path(first["path"]) / "metrics.json").write_text("{}", encoding="utf-8")
        second = self.run_case()
        self.assertFalse(second["reused"])

    def test_missing_data_and_invalid_gzip_fail_without_success_manifest(self):
        self.partition.unlink()
        with self.assertRaisesRegex(ValueError, "没有找到"):
            self.run_case()
        broken = self.partition.with_suffix(".ndjson.gz")
        broken.write_bytes(gzip.compress(b'{"marketId":"broken"}\n')[:-4])
        with self.assertRaises(EOFError):
            self.run_case()
        paths = list((self.root / "outputs/TEST_CASE").glob("*/manifest.json"))
        self.assertTrue(paths)
        self.assertTrue(all(read_json(path)["status"] == "failed" for path in paths))

    def test_current_utc_hour_is_excluded_by_default(self):
        now = datetime.now(timezone.utc)
        current = self.root / "events" / now.strftime("date=%Y-%m-%d/hour=%H") / "part-001.ndjson"
        write_events(current, market_events())
        cutoff = now.strftime("date=%Y-%m-%d/hour=%H")
        self.assertNotIn(current, event_files(self.root / "events", cutoff, False))
        self.assertIn(current, event_files(self.root / "events", cutoff, True))

    def test_replay_consumes_actual_depth_at_every_martingale_step(self):
        raw = config("entry_replay")
        raw["cases"] = [{"case_id": "Base", "where": {"strategy": "D1"}, "rounds": 11, "bankroll": 2047}]
        write_json(self.config_path, raw)
        entries = [{"marketId": str(i), "executionUs": i * 600000000, "endUs": (i * 600 + 300) * 1000000,
                    "strategy": "D1", "side": "UP", "odds": "gross_le_050", "remaining": 90,
                    "levels": [[.4, 3], [.5, 100]], "won": i == 2, "split": "test"} for i in range(3)]
        write_json(self.root / "entries.json", entries)
        result = self.run_case()
        import pyarrow.parquet as pq
        ledger = pq.read_table(Path(result["path"]) / "trades.parquet").to_pylist()
        self.assertEqual([r["budget"] for r in ledger], [1., 2., 4.])
        self.assertGreater(ledger[2]["vwap"], ledger[0]["vwap"])
        metrics = read_json(Path(result["path"]) / "metrics.json")["Base"]
        self.assertEqual(metrics["timeSegments"]["test"]["netPnl"], metrics["netPnl"])

    def test_duplicate_scenarios_and_outcome_filter_are_rejected(self):
        raw = config("entry_replay")
        raw["cases"] = [{"case_id": "Base", "where": {"won": True}}]
        write_json(self.config_path, raw)
        with self.assertRaisesRegex(ValueError, "禁止按输赢"):
            load_config(self.config_path)
        raw["cases"][0]["where"] = {}
        write_json(self.config_path, raw)
        entry = {"marketId": "1", "executionUs": 0, "endUs": 300000000, "strategy": "D1", "side": "UP",
                 "odds": "gross_le_050", "remaining": 90, "levels": [[.4, 100]], "won": True}
        write_json(self.root / "entries.json", [entry, entry])
        with self.assertRaisesRegex(ValueError, "重复市场"):
            self.run_case()

    def test_registry_preserves_reports_and_prevents_duplicate_registration(self):
        docs = self.root / "docs"
        docs.mkdir()
        (docs / "研究测试总索引.md").write_text("| T068 | ATR验证 | E8 | 100场 | 仅探索 | [结果](原报告.md) |\n", encoding="utf-8")
        (docs / "原报告.md").write_text("原报告不变", encoding="utf-8")
        catalog = refresh_catalog(self.root)
        self.assertEqual(catalog["experiments"][0]["aliases"], ["E8"])
        self.assertTrue(catalog["experiments"][0]["reports"][0]["exists"])
        with self.assertRaisesRegex(ValueError, "已存在"):
            create_experiment(self.root, "T068", "重复", "重复", "events")
        created = create_experiment(self.root, "T076", "新想法", "假设", "events")
        self.assertEqual(load_config(created / "config.json")["id"], "T076")
        self.assertEqual((docs / "原报告.md").read_text(encoding="utf-8"), "原报告不变")
        with self.assertRaises(ValueError):
            valid_id("../T068")

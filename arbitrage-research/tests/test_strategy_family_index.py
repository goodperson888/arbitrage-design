from __future__ import annotations

import csv
import gzip
import json
import lzma
import time

from arb_research.live.strategy_family_index import StrategyFamilyIndex, family_keys


FIELDS = [
    "category", "minutes", "offset", "ref", "word", "mode", "delay_pair", "n300", "n1s",
    "pnl300", "pnl1s", "winrate300", "winrate1s", "longest300", "longest1s", "across300", "across1s",
]


def write_source(path):
    rows = [
        ["C1", 5, 0, "binance", "ABBA", 0, "300+1000", 80, 90, 2, 3, .60, .70, 4, 3, 4, 3],
        ["C1", 5, 0, "binance", "BAAB", 0, "300+1000", 80, 90, 1, 2, .55, .65, 5, 4, 5, 4],
        ["C2", 10, 1, "poly", "AABB", 1, "300+1000", 20, 20, -1, -2, .45, .40, 8, 8, 8, 8],
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(FIELDS)
        writer.writerows(rows)


def test_family_keys_preserve_variants_but_group_rotations_and_mirrors():
    a = family_keys({"minutes": "5", "offset": "0", "ref": "r", "word": "ABBA", "mode": "0"})
    b = family_keys({"minutes": "5", "offset": "0", "ref": "r", "word": "BAAB", "mode": "0"})
    assert a["variant_id"] != b["variant_id"]
    assert a["rotation_family_id"] == b["rotation_family_id"]
    assert a["mirror_family_id"] == b["mirror_family_id"]


def test_index_filters_children_before_family_aggregation(tmp_path):
    source = tmp_path / "source.csv"
    write_source(source)
    index = StrategyFamilyIndex(tmp_path, source)
    index._build()

    family_rows = index.families(page=1, page_size=20, group_mode="mirror", bothDelayOnly="1")
    assert family_rows["total"] == 1  # the low-quality C2 row is removed before grouping
    assert family_rows["rows"][0]["variant_count"] == 2
    family_id = family_rows["rows"][0]["family_id"]
    details = index.family(family_id, page=1, page_size=20, group_mode="mirror")
    assert details["total"] == 2
    assert {row["word"] for row in details["variants"]} == {"ABBA", "BAAB"}


def test_index_reuses_metadata_and_rebuilds_after_source_change(tmp_path):
    source = tmp_path / "source.csv"
    write_source(source)
    index = StrategyFamilyIndex(tmp_path, source)
    index._build()
    assert index.status()["status"] == "ready"
    before = index.status()["sourceHash"]
    assert index.ensure()["status"] == "ready"
    time.sleep(0.001)
    with source.open("a", encoding="utf-8") as handle:
        handle.write("\n")
    assert index.ensure()["status"] in {"queued", "building", "stale"}
    if index._worker:
        index._worker.join(timeout=5)
    assert index.status()["status"] == "ready"
    assert index.status()["sourceHash"] != before


def test_index_reads_compressed_source(tmp_path):
    plain = tmp_path / "source.csv"
    compressed = tmp_path / "source.csv.gz"
    write_source(plain)
    with plain.open("rb") as source, compressed.open("wb") as raw:
        with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as target:
            target.write(source.read())

    index = StrategyFamilyIndex(tmp_path, compressed)
    index._build()
    result = index.families(page=1, page_size=20, group_mode="mirror", bothDelayOnly="1")
    assert index.status()["status"] == "ready"
    assert result["total"] == 1
    assert result["rows"][0]["variant_count"] == 2


def test_index_reads_xz_source(tmp_path):
    plain = tmp_path / "source.csv"
    compressed = tmp_path / "source.csv.xz"
    write_source(plain)
    with plain.open("rb") as source, compressed.open("wb") as raw:
        with lzma.LZMAFile(raw, mode="wb", preset=6) as target:
            target.write(source.read())

    index = StrategyFamilyIndex(tmp_path, compressed)
    index._build()
    result = index.families(page=1, page_size=20, group_mode="mirror", bothDelayOnly="1")
    assert index.status()["status"] == "ready"
    assert result["total"] == 1


def test_paper_index_keeps_real_account_id_for_lazy_details_and_export(tmp_path):
    journal = tmp_path / "inventory.ndjson"
    account = {
        "id": "inventory:T073:martin11", "rule": "T073", "name": "ATR距离≥1.0",
        "sizing": "martin11", "wins": 3, "losses": 1, "pnl": "4.25",
        "cash": "2051.25", "maxDrawdown": "2.0", "maxLossStreak": 1,
        "initialCapital": "2047", "startedUs": 123456789,
    }
    journal.write_text(json.dumps({"accountId": account["id"], "account": account}) + "\n", encoding="utf-8")
    index = StrategyFamilyIndex(tmp_path / "data", paper_journals={"inventory": journal})
    index._build()

    family = index.families(page=1, page_size=20, group_mode="mirror")["rows"][0]["family_id"]
    variant = index.family(family, page=1, page_size=20, group_mode="mirror")["variants"][0]
    assert variant["paper_account_id"] == account["id"]
    assert variant["paper_source"] == "inventory"
    assert variant["paper_wins"] == 3
    assert index._read_metadata()["schemaVersion"] == 4


def test_paper_index_resolves_registry_name_even_for_v2_batch_source(tmp_path):
    journal = tmp_path / "methods.ndjson"
    account = {
        "id": "principal-resume-methods-v2-d300:H092-01:martin11",
        "rule": "H092-01", "name": "H092-01", "sizing": "martin11",
        "wins": 1, "losses": 0, "pnl": "0.25", "cash": "2047.25",
        "maxDrawdown": "0", "startedUs": 123456789,
    }
    journal.write_text(json.dumps({"accountId": account["id"], "account": account}) + "\n", encoding="utf-8")
    index = StrategyFamilyIndex(tmp_path / "data", paper_journals={"principal-resume-methods-v2-d300": journal})
    index._build()

    result = index.families(page=1, page_size=20, group_mode="mirror", paperSource="principal-resume-methods-v2-d300")
    assert result["sources"][0]["source"] == "principal-resume-methods-v2-d300"
    assert index.families(page=1, page_size=20, group_mode="mirror", paperSource="new-methods")["total"] == 1
    family = result["rows"][0]["family_id"]
    variant = index.family(family, page=1, page_size=20, group_mode="mirror")["variants"][0]
    assert variant["display_name"] == "当前批次规则 H092-01"


def test_paper_index_keeps_same_rule_in_separate_source_families(tmp_path):
    journals = {}
    for source, account_id, pnl in (
        ("principal-resume-methods-v2-d300", "a", "1.0"),
        ("v2-execution-new-methods-20261213-d300", "b", "2.0"),
    ):
        journal = tmp_path / f"{account_id}.ndjson"
        account = {
            "id": account_id, "rule": "H093-01", "name": "H093-01", "sizing": "martin11",
            "wins": 2, "losses": 1, "pnl": pnl, "cash": "100", "maxDrawdown": "1",
            "maxLossStreak": 1, "initialCapital": "100", "startedUs": 123,
        }
        journal.write_text(json.dumps({"accountId": account_id, "account": account}) + "\n", encoding="utf-8")
        journals[source] = journal
    index = StrategyFamilyIndex(tmp_path / "data", paper_journals=journals)
    index._build()
    result = index.families(page=1, page_size=20, group_mode="mirror", paperSource="new-methods")
    assert result["total"] == 2
    assert {row["paper_source"] for row in result["rows"]} == set(journals)


def test_current_filter_uses_only_newest_methods_source(tmp_path):
    journals = {}
    for source in ("new-methods-20261206-d300", "principal-resume-methods-v2-d300"):
        journal = tmp_path / (source + ".ndjson")
        account = {"id": source, "rule": "H093-01", "name": "H093-01", "sizing": "fixed",
                   "wins": 1, "losses": 0, "pnl": "1", "cash": "100", "maxDrawdown": "0",
                   "maxLossStreak": 0, "initialCapital": "100", "startedUs": 1}
        journal.write_text(json.dumps({"accountId": source, "account": account}) + "\n", encoding="utf-8")
        journals[source] = journal
    index = StrategyFamilyIndex(tmp_path / "data", paper_journals=journals)
    index._build()
    result = index.families(page=1, page_size=20, paperSource="current")
    assert result["total"] == 1
    assert result["rows"][0]["paper_source"] == "principal-resume-methods-v2-d300"

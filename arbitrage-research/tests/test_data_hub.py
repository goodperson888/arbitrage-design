"""Transfer real-format synthetic logs; originals and running ledgers stay intact."""
from __future__ import annotations

import gzip
import io
import json
from pathlib import Path
import threading
from uuid import uuid4
import zipfile

import pytest

from arb_research.live.data_hub.archives import object_rows, validated_archive
from arb_research.live.data_hub.common import Cancelled, canonical, date_us, digest, selection
from arb_research.live.data_hub.exporter import export_package
from arb_research.live.data_hub.registry import Registry
from arb_research.live.data_hub.service import DataHub


def write_rows(path, rows, *, compressed=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = b"".join(canonical(row) + b"\n" for row in rows)
    path.write_bytes(gzip.compress(raw, mtime=0) if compressed else raw)
    return path


def account(at, pnl="0", *, version="v1"):
    return dict(type="SETTLED", atUs=str(at), fingerprint="frozen", marketId="btc-updown-5m-1",
                metadata=dict(definitionVersion=version),
                account=dict(id="inventory:A5:martin11", rule="A5", sizing="martin11", pnl=pnl,
                             cash="2047", completedPnl="2.75", completedRounds=3, wins=3, losses=1,
                             fills=4, maxDrawdown="1.125", maxLossStreak=1, step=0))


@pytest.fixture
def data(tmp_path):
    root = tmp_path / "源数据 # 目录"
    paper = root / "live_monitor"
    at = date_us("2026-12-01")
    journal = write_rows(paper / "candidates/inventory-v1/accounts.ndjson", [account(at, "1.25"), account(at+1, "2.5")])
    write_rows(root / "cross_market_validation/features/date=2026-11-30/a.ndjson.gz",
               [dict(receivedTimeUs=str(at), marketId="five", price="0.6")], compressed=True)
    write_rows(root / "cross_market_validation_15m/polymarket_snapshots/date=2026-11-30/a.ndjson.gz",
               [dict(receivedTimeUs=str(at), marketId="fifteen", vwap10="0.51", worstPrice="0.52")], compressed=True)
    write_rows(root / "cross_market_validation_15m/labels/a.ndjson", [dict(receivedTimeUs=str(at), marketId="fifteen", winner="UP")])
    return root, paper, journal, at


def export(data, tmp_path, **options):
    root, paper, _, _ = data
    directory = tmp_path / "发送端"
    directory.mkdir(exist_ok=True)
    return export_package(paper, root, directory, dict(id="a"*32, label="Windows采集机"),
                          selection(options), lambda: None, lambda **_kw: None)


def rows_in(path):
    with validated_archive(path) as (archive, manifest):
        return manifest, [(entry, number, row) for entry in manifest["entries"]
                          for number, row in object_rows(archive, entry)]


def import_file(registry, path):
    preview_id = uuid4().hex
    preview = registry.preview(path, preview_id, lambda: None, lambda **_kw: None)
    result = registry.commit(path, preview_id, lambda: None, lambda **_kw: None)
    return preview, result


def test_public_execution_parameters_travel_with_market_package(data, tmp_path):
    _, paper, _, at = data
    write_rows(paper/'execution_metadata/2026-12-01/00.ndjson',
               [dict(type='EXECUTION_METADATA', atUs=at, marketId='five', rate='.05',
                     exponent='1', books=dict(UP=dict(tickSize='.01', minShares='5')))])
    _, rows = rows_in(export(data, tmp_path, kind='market')['path'])
    metadata = [r for e, _, r in rows if '/execution_metadata/' in e['stream']]
    assert len(metadata) == 1 and metadata[0]['books']['UP']['minShares'] == '5'
    _, rows = rows_in(export(data, tmp_path)['path'])
    assert not any('/execution_metadata/' in e['stream'] for e, _, _ in rows)


def test_statistics_market_roundtrip_and_no_live_mutation(data, tmp_path):
    root, paper, journal, at = data
    original = journal.read_bytes()
    (paper / ".env").write_text("PRIVATE_KEY=not-exported")
    (paper / "state").mkdir()
    (paper / "state/private.json").write_text('{"secret":"no"}')
    write_rows(paper / "raw/a.ndjson", [dict(atUs=at, privateKey="do-not-copy", proxy="http://secret")])
    stats = export(data, tmp_path)
    manifest, rows = rows_in(stats["path"])
    assert manifest["selection"]["periods"] == [5, 15]
    assert len(rows) == 3
    assert not any("raw/" in e["stream"] or ".env" in e["stream"] or "/state/" in e["stream"] for e, _, _ in rows)
    market = export(data, tmp_path, kind="market")
    manifest, rows = rows_in(market["path"])
    assert {e["period"] for e, _, _ in rows} == {5, 15}
    assert any(row.get("vwap10") == "0.51" for _, _, row in rows)
    assert next(row for e, _, row in rows if "/raw/" in e["stream"])["privateKey"] == "[已移除凭据]"
    registry = Registry(tmp_path / "接收端 # 数据")
    preview, committed = import_file(registry, market["path"])
    assert preview["canImport"] and committed["newRecords"] == len(rows)
    query = registry.query()
    assert query["summary"]["uniqueMarkets"] == 3
    assert query["accounts"][0]["pnl"] == "2.5"
    assert query["accounts"][0]["scope"] == "source_cumulative_snapshot"
    view = registry.materialize("a"*32, lambda: None, lambda **_kw: None)
    target = Path(view["path"])
    assert (target / "COLLECTION.json").is_file()
    assert (target / "live_monitor/candidates/inventory-v1/accounts.ndjson").read_bytes() == original
    assert (target / "cross_market_validation_15m/polymarket_snapshots/date=2026-11-30/a.ndjson").is_file()
    assert journal.read_bytes() == original
    assert not (paper / "collection.sqlite3").exists()


def test_incremental_overlap_dedup_and_reversible_undo(data, tmp_path):
    _, _, journal, at = data
    first = export(data, tmp_path)
    second = export(data, tmp_path)
    assert second["records"] == 0
    with journal.open("ab") as handle:
        handle.write(canonical(account(at+2, "3.5")) + b"\n")
    incremental = export(data, tmp_path)
    assert incremental["records"] == 1
    registry = Registry(tmp_path / "归集")
    import_file(registry, first["path"])
    preview, result = import_file(registry, first["path"])
    assert preview["duplicateRecords"] == 3 and result["alreadyImported"]
    import_file(registry, incremental["path"])
    full = export(data, tmp_path, incremental=False)
    preview, result = import_file(registry, full["path"])
    assert preview["duplicateRecords"] == 4 and result["newRecords"] == 0
    registry.undo(first["packageId"])
    registry.undo(incremental["packageId"])
    assert registry.query()["accounts"][0]["pnl"] == "3.5"
    registry.undo(full["packageId"])
    assert not registry.query()["accounts"]
    import_file(registry, full["path"])
    assert registry.query()["accounts"][0]["pnl"] == "3.5"


def test_changed_history_conflicts_never_overwrite(data, tmp_path):
    _, _, journal, at = data
    first = export(data, tmp_path)
    registry = Registry(tmp_path / "归集")
    import_file(registry, first["path"])
    write_rows(journal, [account(at, "999")])
    with pytest.raises(ValueError, match="历史"):
        export(data, tmp_path)
    changed = export(data, tmp_path, incremental=False)
    preview_id = uuid4().hex
    preview = registry.preview(changed["path"], preview_id, lambda: None, lambda **_kw: None)
    assert not preview["canImport"] and preview["conflicts"] == 1
    with pytest.raises(ValueError, match="冲突"):
        registry.commit(changed["path"], preview_id, lambda: None, lambda **_kw: None)
    assert registry.query()["accounts"][0]["pnl"] == "2.5"


def test_dates_use_beijing_and_snapshots_keep_cumulative_scope(data, tmp_path):
    _, paper, journal, at = data
    write_rows(journal, [account(at-1, "1"), account(at, "2"), account(at+86_400_000_000, "3")])
    package = export(data, tmp_path, **{"from": "2026-12-01", "to": "2026-12-01"})
    _, rows = rows_in(package["path"])
    assert [row["account"]["pnl"] for _, _, row in rows if "account" in row] == ["2"]
    registry = Registry(tmp_path / "归集")
    import_file(registry, package["path"])
    assert registry.query()["accountingScope"] == "source_cumulative_snapshot"
    assert registry.query()["accounts"][0]["pnl"] == "2"


def test_sources_and_definition_versions_remain_independent(data, tmp_path):
    _, _, journal, at = data
    write_rows(journal, [account(at, "1", version="v1"), account(at+1, "2", version="v2")])
    first = export(data, tmp_path)
    registry = Registry(tmp_path / "归集")
    import_file(registry, first["path"])
    other_dir = tmp_path / "another-export"
    other_dir.mkdir()
    second = export_package(data[1], data[0], other_dir, dict(id="b"*32, label="另一台电脑"),
                            selection({}), lambda: None, lambda **_kw: None)
    import_file(registry, second["path"])
    result = registry.query()
    assert len(result["accounts"]) == 4 and len(result["sources"]) == 2
    assert len(registry.query(source="b"*32, search="A5", sizing="martin11")["accounts"]) == 2
    assert result["summary"]["uniqueMarkets"] == 2  # shared markets are not extra independent samples


def rewrite_zip(path, target, transform):
    with zipfile.ZipFile(path) as archive:
        contents = {name: archive.read(name) for name in archive.namelist()}
    manifest = json.loads(contents["manifest.json"])
    transform(manifest, contents)
    manifest["contentHash"] = digest({k: v for k, v in manifest.items() if k != "contentHash"})
    contents["manifest.json"] = canonical(manifest)
    with zipfile.ZipFile(target, "w") as archive:
        for name, value in contents.items():
            archive.writestr(name, value)
    return target


@pytest.mark.parametrize("stream", ["../escape.ndjson", "live_monitor/raw/code.py", "live_monitor/raw/CON.ndjson", "live_monitor/raw/a\\x.ndjson"])
def test_rejects_non_data_and_unsafe_paths(data, tmp_path, stream):
    package = export(data, tmp_path)
    bad = rewrite_zip(package["path"], tmp_path / "bad.zip", lambda m, _: m["entries"][0].update(stream=stream))
    with pytest.raises(ValueError):
        rows_in(bad)


def test_package_collision_and_wrong_preview_are_rejected(data, tmp_path):
    first = export(data, tmp_path)
    registry = Registry(tmp_path / "归集")
    import_file(registry, first["path"])
    bad = rewrite_zip(first["path"], tmp_path / "collision.zip", lambda m, _: m["source"].update(label="different"))
    preview_id = uuid4().hex
    registry.preview(bad, preview_id, lambda: None, lambda **_kw: None)
    with pytest.raises(ValueError, match="标识冲突"):
        registry.commit(bad, preview_id, lambda: None, lambda **_kw: None)
    with pytest.raises(ValueError, match="预览"):
        registry.commit(first["path"], preview_id, lambda: None, lambda **_kw: None)


def test_partial_gzip_and_empty_logs_do_not_advance_past_complete_rows(data, tmp_path):
    root, paper, _, at = data
    partial = root / "cross_market_validation_15m/features/a.ndjson.gz"
    write_rows(partial, [dict(receivedTimeUs=at, x=1)], compressed=True)
    complete = partial.read_bytes()
    partial.write_bytes(complete[:-5])
    empty = write_rows(paper / "paper/empty.ndjson", [])
    first = export(data, tmp_path, kind="market")
    assert first["warningCount"] > 0
    second = export(data, tmp_path, kind="market")
    assert second["records"] == 0
    partial.write_bytes(complete)
    third = export(data, tmp_path, kind="market")
    assert third["records"] == 0 and third["warningCount"] == 0
    empty.write_bytes(canonical(dict(atUs=at, x=2)) + b"\n")
    assert export(data, tmp_path, kind="market")["records"] == 1


def test_context_versions_are_content_addressed_and_do_not_conflict(data, tmp_path):
    manifest_path = data[1] / "candidates/batches/test/manifest.json"
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_bytes(canonical(dict(version="v1")))
    first = export(data, tmp_path)
    assert first["contextRecords"] == 1
    registry = Registry(tmp_path / "归集")
    import_file(registry, first["path"])
    manifest_path.write_bytes(canonical(dict(version="v2")))
    second = export(data, tmp_path)
    assert second["records"] == 0 and second["contextRecords"] == 1
    preview, _ = import_file(registry, second["path"])
    assert preview["newRecords"] == 1 and preview["conflicts"] == 0
    view = registry.materialize("a"*32, lambda: None, lambda **_kw: None)
    assert len(list((Path(view["path"]) / "context").glob("*.json"))) == 2


def test_account_restarts_keep_separate_cumulative_snapshots(data, tmp_path):
    first, second = account(data[3], "10"), account(data[3]+1, "1")
    first["account"]["startedUs"] = data[3] - 100
    second["account"]["startedUs"] = data[3]
    write_rows(data[2], [first, second])
    package = export(data, tmp_path)
    registry = Registry(tmp_path / "归集")
    import_file(registry, package["path"])
    assert {row["pnl"] for row in registry.query()["accounts"]} == {"10", "1"}


def test_changed_object_bytes_and_cancellation_during_export(data, tmp_path):
    package = export(data, tmp_path)

    def tamper(manifest, files):
        name = f"objects/{manifest['entries'][0]['sha256']}.ndjson"
        files[name] = files[name].replace(b'"value":', b'"vxlue":', 1)

    bad = rewrite_zip(package["path"], tmp_path / "bytes-changed.zip", tamper)
    with pytest.raises(ValueError, match="校验失败"):
        rows_in(bad)
    directory = tmp_path / "cancel-export"
    directory.mkdir()
    cancelled = False

    def progress(**kwargs):
        nonlocal cancelled
        cancelled = True

    def check():
        if cancelled:
            raise Cancelled("cancelled")

    with pytest.raises(Cancelled):
        export_package(data[1], data[0], directory, dict(id="c"*32, label="c"), selection({}), check, progress)
    assert not list((directory / "exports").glob("*.zip"))
    assert not list((directory / "exports").glob("*.partial"))
    result = export_package(data[1], data[0], directory, dict(id="c"*32, label="c"), selection({}), lambda: None, lambda **kw: None)
    assert result["records"] == package["records"]


def test_cancellation_has_no_partial_import_and_incremental_cursor_is_unchanged(data, tmp_path):
    first = export(data, tmp_path)
    registry = Registry(tmp_path / "归集")
    preview_id = uuid4().hex
    registry.preview(first["path"], preview_id, lambda: None, lambda **_kw: None)

    def cancel():
        raise Cancelled("cancelled")

    with pytest.raises(Cancelled):
        registry.commit(first["path"], preview_id, cancel, lambda **_kw: None)
    assert registry.query()["summary"]["records"] == 0
    with pytest.raises(Cancelled):
        export_package(data[1], data[0], tmp_path / "发送端", dict(id="a"*32, label="a"),
                       selection(dict(incremental=False)), cancel, lambda **_kw: None)
    assert export(data, tmp_path)["records"] == 0


def test_cancellation_after_hundreds_of_insertions_rolls_back_whole_import(data, tmp_path):
    write_rows(data[2], [account(data[3] + i, str(i)) for i in range(600)])
    package = export(data, tmp_path)
    registry = Registry(tmp_path / "归集")
    preview_id = uuid4().hex
    registry.preview(package["path"], preview_id, lambda: None, lambda **_kw: None)
    cancelled = False

    def progress(**values):
        nonlocal cancelled
        if values.get("rows", 0) >= 500:
            cancelled = True

    def check():
        if cancelled:
            raise Cancelled("cancelled after insertions")

    with pytest.raises(Cancelled):
        registry.commit(package["path"], preview_id, check, progress)
    assert registry.query()["summary"]["records"] == 0
    assert not registry.query()["imports"]
    result = registry.commit(package["path"], preview_id, lambda: None, lambda **_kw: None)
    assert result["newRecords"] >= 600
    assert registry.query()["accounts"][0]["pnl"] == "599"


def test_service_upload_preview_confirm_and_identity(tmp_path, data):
    package = export(data, tmp_path)
    hub = DataHub(tmp_path / "receiver/live_monitor")
    assert not hub.directory.exists()  # no writes merely constructing a server
    state = hub.state()
    identity = state["identity"]["id"]
    assert hub.source("运行机") == dict(id=identity, label="运行机")
    payload = Path(package["path"]).read_bytes()
    hub.upload(io.BytesIO(payload), len(payload))
    hub._thread.join(timeout=3)
    preview = hub.state()["job"]["result"]
    assert preview["canImport"]
    hub.confirm(preview["previewId"])
    hub._thread.join(timeout=3)
    assert hub.state()["job"]["status"] == "completed"
    assert hub.query()["accounts"][0]["pnl"] == "2.5"
    with pytest.raises(ValueError):
        hub.download("../elsewhere")
    hub.stop()


def test_service_cancel_excludes_second_job_and_stops_cleanly(tmp_path, monkeypatch):
    from arb_research.live.data_hub import service
    entered = threading.Event()

    def wait_for_cancel(*args, **kwargs):
        entered.set()
        hub._event.wait(2)
        args[5]()

    hub = DataHub(tmp_path / "live_monitor")
    monkeypatch.setattr(service, "export_package", wait_for_cancel)
    job = hub.export({})
    assert entered.wait(1)
    with pytest.raises(RuntimeError):
        hub.export({})
    hub.cancel(job["id"])
    hub._thread.join(timeout=3)
    assert hub.state()["job"]["status"] == "cancelled"
    hub.stop()

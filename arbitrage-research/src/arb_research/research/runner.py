"""Immutable experiment runs with data/code invalidation and local cache reuse."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import platform
from importlib.metadata import version
from pathlib import Path
import subprocess
from uuid import uuid4

from .config import load_config
from .datasets import digest, event_index, file_hash, fingerprint_files

RUNNER_VERSION = 1
OUTPUT_FILES = {"config.json", "metrics.json", "report.md", "trades.parquet"}


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str, allow_nan=False) + "\n", encoding="utf-8")


def code_identity() -> dict:
    source = Path(__file__).resolve().parents[1]
    hashes = {str(path.relative_to(source)): file_hash(path) for path in sorted(source.rglob("*.py"))}
    try:
        revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=source, capture_output=True, text=True, check=False)
        head = revision.stdout.strip() or None
    except OSError:
        head = None
    return {"sourceHash": digest(hashes), "files": hashes, "gitHead": head, "runnerVersion": RUNNER_VERSION,
            "runtime": {"python": platform.python_version(), "os": platform.system(), "machine": platform.machine(),
                        "pyarrow": version("pyarrow")}}


def completed_runs(root: Path, experiment_id: str) -> list[Path]:
    base = root / "outputs" / experiment_id
    paths = []
    for path in base.glob("*/manifest.json"):
        if path.parent.name.startswith("."):
            continue
        try:
            if json.loads(path.read_text(encoding="utf-8")).get("status") == "complete":
                paths.append(path.parent)
        except (OSError, ValueError):
            continue
    return sorted(paths, reverse=True)


def reusable_run(root: Path, experiment_id: str, key: str) -> Path | None:
    for path in completed_runs(root, experiment_id):
        manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        if (manifest.get("runKey") == key and set(manifest.get("outputs", {})) == OUTPUT_FILES
                and all((path / name).is_file() and file_hash(path / name) == sha
                        for name, sha in manifest.get("outputs", {}).items())):
            return path
    return None


def acceptance(config: dict, metrics: dict) -> dict:
    gate = config.get("acceptance")
    if not gate:
        return {"status": "not-configured", "note": "未设置验收门槛，不能自动判定策略有效"}
    allowed = {"min_trades", "min_test_trades", "min_roi", "require_positive_test_pnl"}
    if set(gate) - allowed:
        raise ValueError("未知验收门槛字段")
    result = {}
    for case_id, row in metrics.items():
        test = row.get("timeSegments", {}).get("test", {})
        reasons = []
        if row["n"] < gate.get("min_trades", 0):
            reasons.append("成交样本不足")
        if test.get("n", 0) < gate.get("min_test_trades", 0):
            reasons.append("末段成交样本不足")
        if row.get("roi") is None or row["roi"] < gate.get("min_roi", 0):
            reasons.append("收益率未达门槛")
        if gate.get("require_positive_test_pnl") and test.get("netPnl", 0) <= 0:
            reasons.append("末段净收益未大于零")
        if row.get("fillsOutsideFullCoverage", 0):
            reasons.append("存在完整窗口覆盖不足的成交")
        result[case_id] = {"passed": not reasons, "reasons": reasons}
    return {"status": "evaluated", "criteria": gate, "cases": result,
            "note": "仅为研究门槛，不自动更改纸上或实盘策略"}


def render_report(config: dict, metrics: dict, manifest: dict) -> str:
    lines = [f"# {config['id']}：{config['title']}", "", config["hypothesis"], "",
             f"运行编号：`{manifest['runId']}`。基线：`{config['baseline']}`。",
             f"数据指纹：`{manifest['dataHash']}`；代码指纹：`{manifest['code']['sourceHash']}`。", "",
             "每个 case 独立统计。净收益已扣该配置的手续费；亏损按官方结算归零、胜利按份额兑付。", "",
             "| 对照 | 成交 | 胜/负 | 胜率 | 净收益 U | 投入收益率 | 最长连亏 | 最大回撤 U |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    counters = manifest["counters"]
    if counters.get("firstMarketStartUs") is not None and counters.get("lastMarketEndUs") is not None:
        start, end = (datetime.fromtimestamp(counters[k] / 1e6, timezone.utc).isoformat()
                      for k in ("firstMarketStartUs", "lastMarketEndUs"))
        lines[4:4] = [f"输入已结算机会的场次范围（UTC）：{start} 至 {end}。", ""]
    def percent(value):
        return "—" if value is None else f"{value:.2%}"
    for case_id, row in metrics.items():
        lines.append(f"| {case_id} | {row['n']} | {row['wins']}/{row['losses']} | {percent(row['winRate'])} | "
                     f"{row['netPnl']:.6f} | {percent(row['roi'])} | {row['maxConsecutiveLosses']} | {row['maxDrawdown']:.6f} |")
    lines += ["", "## 基线比较", ""]
    baseline = metrics[config["baseline"]]
    for case_id, row in metrics.items():
        if case_id != config["baseline"]:
            lines.append(f"- {case_id}：净收益差 {row['netPnl'] - baseline['netPnl']:+.6f} U，成交差 {row['n'] - baseline['n']:+d} 笔。")
    lines += ["", "## 按原时间分段", "", "分段统计保留全程账本的实际仓位；没有随机切分或重置倍投。", "",
              "| 对照 | 分段 | 成交 | 胜率 | 净收益 U |", "|---|---|---:|---:|---:|"]
    for case_id, row in metrics.items():
        for split, segment in row.get("timeSegments", {}).items():
            lines.append(f"| {case_id} | {split} | {segment['n']} | {percent(segment['winRate'])} | {segment['netPnl']:.6f} |")
    lines += ["", "## 验收与数据边界", "", "```json",
              json.dumps(manifest["acceptance"], ensure_ascii=False, indent=2), "```", ""]
    if config["engine"] == "entry_replay":
        lines += ["本次复用冻结入场情景，保留原始信号和时间分段，不代表新增行情的验证。",
                  "每一级倍投重新检查决策与执行盘口的深度和实际手续费；未按固定金额盈亏等比例放大。",
                  "如需改变信号阈值或扩大入场范围，应重新提取机会，不能从本文件外推。"]
    else:
        lines += ["沿用 live_strategy_cache v1 的成交口径，固定份额、持有到结算，未模拟订单延迟或资金共享。",
                  "UP/DOWN case 独立账户，不能直接相加当作共享账户收益。",
                  "按已结算市场时间顺序作 60%/20%/20% 描述性分段；已有历史上选过参数，不是独立样本外证明。"]
        for case_id, row in metrics.items():
            lines.append(f"{case_id}：{row['settledMarketCount']} 个结算市场，完整窗口覆盖 {row['coverageQualifiedMarketCount']} 个，"
                         f"完整窗口外成交 {row['fillsOutsideFullCoverage']} 笔。")
    lines += ["", "[参数快照](config.json) · [数据与版本清单](manifest.json) · [完整统计](metrics.json) · [成交明细](trades.parquet)", ""]
    return "\n".join(lines)


def event_files(source: Path, cutoff: str, include_open_hour: bool) -> list[Path]:
    return sorted(p for p in source.glob("date=*/hour=*/part-*.ndjson*")
                  if include_open_hour or "/".join(p.relative_to(source).parts[:2]) < cutoff)


def run_experiment(root: Path, config_path: Path, *, fresh: bool = False, verify_data: bool = False) -> dict:
    from ..platform_io import exclusive_lock

    cache_root = root / "data/derived/research"
    cache_root.mkdir(parents=True, exist_ok=True)
    # Cross-platform OS lock releases on exit/crash; concurrent runs cannot mix
    # cache generations or fingerprint checkpoints.
    with exclusive_lock(cache_root / "runner.lock"):
        return _run_experiment(root, config_path, fresh=fresh, verify_data=verify_data)


def _run_experiment(root: Path, config_path: Path, *, fresh: bool, verify_data: bool) -> dict:
    from . import adapters

    root = root.resolve()
    config = load_config(config_path)
    source = (root / config["dataset"]["path"]).resolve()
    cutoff = datetime.now(timezone.utc).strftime("date=%Y-%m-%d/hour=%H")
    include_open = config["dataset"].get("include_open_hour", False)
    if config["engine"] == "cached_cases":
        files = event_files(source, cutoff, include_open)
    else:
        files = [source]
    fingerprint_cache = root / "data/derived/research/fingerprints.sqlite3"
    sources = fingerprint_files(files, fingerprint_cache, verify=verify_data)
    code = code_identity()
    config_hash, data_hash = digest(config), digest(sources)
    execution_key = digest({"code": code["sourceHash"], "runtime": code["runtime"]})
    key = digest({"config": config_hash, "data": data_hash, "execution": execution_key, "runner": RUNNER_VERSION})
    previous = reusable_run(root, config["id"], key)
    if previous and not fresh:
        return {"reused": True, "path": str(previous), "runId": previous.name}
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + key[:8]
    parent = root / "outputs" / config["id"]
    parent.mkdir(parents=True, exist_ok=True)
    pending = parent / (".pending-" + uuid4().hex)
    pending.mkdir()
    manifest = {"schema_version": 1, "experimentId": config["id"], "runId": run_id, "runKey": key,
                "status": "running", "configHash": config_hash, "dataHash": data_hash, "code": code,
                "sources": sources, "engine": config["engine"], "createdAtUtc": datetime.now(timezone.utc).isoformat()}
    manifest["inputSelection"] = {"excludeHoursAtOrAfter": None if include_open else cutoff}
    try:
        if config["engine"] == "entry_replay":
            metrics, trades, counters = adapters.entry_replay(source, config["cases"])
        else:
            cache = root / "data/derived/research" / ("events-" + digest(str(source))[:16] + ".sqlite3")
            connection, counters = event_index(source, sources, cache)
            try:
                connection.execute("CREATE TABLE IF NOT EXISTS research_code(hash TEXT)")
                old = connection.execute("SELECT hash FROM research_code").fetchone()
                if old is None or old[0] != execution_key:
                    connection.execute("DELETE FROM case_results")
                    connection.execute("DELETE FROM research_code")
                    connection.execute("INSERT INTO research_code VALUES(?)", (execution_key,))
                    connection.commit()
                metrics, trades, evaluated = adapters.cached_cases(connection, config["cases"])
                counters.update(evaluated)
            finally:
                connection.close()
        # Detect source rotation, removal, addition and concurrent append before publishing.
        after_files = event_files(source, cutoff, include_open) if source.is_dir() else [source]
        if fingerprint_files(after_files, fingerprint_cache, verify=verify_data) != sources:
            raise ValueError("运行期间输入数据发生改变，本次不发布成功结果；请复验稳定分区")
        import pyarrow as pa
        import pyarrow.parquet as pq

        table = pa.Table.from_pylist(trades) if trades else pa.table({"caseId": pa.array([], type=pa.string()),
                                                                   "marketId": pa.array([], type=pa.string())})
        pq.write_table(table, pending / "trades.parquet", compression="zstd")
        manifest.update({"status": "complete", "counters": counters, "acceptance": acceptance(config, metrics),
                         "completedAtUtc": datetime.now(timezone.utc).isoformat(),
                         "executionModel": "t065-budget-v1" if config["engine"] == "entry_replay" else "live-strategy-cache-v1"})
        write_json(pending / "config.json", config)
        write_json(pending / "metrics.json", metrics)
        (pending / "report.md").write_text(render_report(config, metrics, manifest), encoding="utf-8")
        manifest["outputs"] = {name: file_hash(pending / name) for name in ("config.json", "metrics.json", "report.md", "trades.parquet")}
        write_json(pending / "manifest.json", manifest)
        destination = parent / run_id
        pending.rename(destination)
        return {"reused": False, "path": str(destination), "runId": run_id, "counters": counters}
    except BaseException as exc:
        manifest.update({"status": "failed", "error": f"{type(exc).__name__}: {exc}"})
        write_json(pending / "manifest.json", manifest)
        pending.rename(parent / (run_id + "-failed"))
        raise

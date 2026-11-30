"""Research-only command surface; no collectors or orders are started here."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .catalog import all_experiments, experiment_config, refresh_catalog, valid_id
from .runner import completed_runs, run_experiment, write_json


def default_root() -> Path:
    return Path(__file__).resolve().parents[3]


def default_case(side: str) -> dict:
    return {"case_id": side, "outcome": side, "trigger": "buy_trade", "price_min": "0.80", "price_max": "0.85",
            "execution_price_cap": "0.85", "entry_vwap_min": "0.80", "max_remaining_seconds": 90,
            "min_remaining_seconds": 30, "quantity": "10", "min_trade_size": "10", "entry_momentum_min": "0.01",
            "entry_momentum_lookback_seconds": 5, "max_book_age_ms": 2000, "fee_model": "polymarket_crypto_taker",
            "fee_rate": "0.07"}


def create_experiment(root: Path, identifier: str, title: str, hypothesis: str, dataset: str) -> Path:
    valid_id(identifier)
    if identifier in {row["id"] for row in all_experiments(root)}:
        raise ValueError(f"编号 {identifier} 已存在，不能覆盖历史实验")
    path = root / "experiments" / identifier
    path.mkdir(parents=True, exist_ok=False)
    config = {"schema_version": 1, "id": identifier, "title": title, "hypothesis": hypothesis,
              "engine": "cached_cases", "dataset": {"path": dataset}, "baseline": "DOWN",
              "cases": [default_case("DOWN"), default_case("UP")],
              "acceptance": {"min_trades": 100, "min_test_trades": 20, "min_roi": 0,
                             "require_positive_test_pnl": True}}
    write_json(path / "config.json", config)
    (path / "README.md").write_text(f"# {identifier}：{title}\n\n{hypothesis}\n\n"
                                    "## 固定比较\n\n初始模板为 UP/DOWN 独立固定10份；请先修改 config.json，"
                                    "每个 case 只改变一个要验证的因素。\n\n"
                                    "## 验收与结论\n\n"
                                    "门槛见 config.json。运行报告在 outputs/编号/运行编号/，同一实验的新数据复验不会覆盖历史结果。\n",
                                    encoding="utf-8")
    return path


def compare_runs(left: Path, right: Path) -> dict:
    manifests = [json.loads((p / "manifest.json").read_text(encoding="utf-8")) for p in (left, right)]
    if any(m.get("status") != "complete" for m in manifests):
        raise ValueError("只能比较完整成功的运行")
    data_same = manifests[0]["dataHash"] == manifests[1]["dataHash"]
    metrics = [json.loads((p / "metrics.json").read_text(encoding="utf-8")) for p in (left, right)]
    changes = {}
    for case_id in sorted(metrics[0].keys() & metrics[1].keys()):
        a, b = metrics[0][case_id], metrics[1][case_id]
        changes[case_id] = {"tradeDelta": b["n"] - a["n"], "pnlDelta": b["netPnl"] - a["netPnl"],
                            "beforeWinRate": a["winRate"], "afterWinRate": b["winRate"]}
    return {"sameDataset": data_same, "sameCode": manifests[0]["code"]["sourceHash"] == manifests[1]["code"]["sourceHash"],
            "sameConfiguration": manifests[0]["configHash"] == manifests[1]["configHash"], "cases": changes,
            "interpretation": "同数据对照" if data_same else "数据范围不同，不能将差额归因于策略参数"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="arb-study", description="登记、查询、运行和复验研究；不启动监控或实盘")
    parser.add_argument("--root", type=Path, default=default_root(), help="研究项目目录")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("catalog", help="查询历史与已配置实验")
    listing.add_argument("--refresh", action="store_true", help="从原始总索引更新机器目录")
    listing.add_argument("--query", default="", help="按编号、名称、状态或E编号筛选")
    show = commands.add_parser("show", help="查看实验、报告路径和最新运行")
    show.add_argument("id")
    new = commands.add_parser("new", help="登记新想法，生成参数和说明模板")
    new.add_argument("id")
    new.add_argument("--title", required=True)
    new.add_argument("--hypothesis", required=True)
    new.add_argument("--dataset", default="data/live_monitor/events")
    for name in ("run", "revalidate"):
        command = commands.add_parser(name, help="运行配置；新数据自动复验，无变化复用结果")
        command.add_argument("id", nargs="?", help="已登记的实验编号")
        command.add_argument("--config", type=Path, help="直接指定配置文件")
        command.add_argument("--fresh", action="store_true", help="强制生成新运行，仍复用有效数据索引")
        command.add_argument("--verify-data", action="store_true", help="重新逐字节校验全部输入，而非按文件元数据复用指纹")
    runs = commands.add_parser("runs", help="查看某实验全部成功运行")
    runs.add_argument("id")
    compare = commands.add_parser("compare", help="比较两个运行目录，并核对数据/代码/参数口径")
    compare.add_argument("left", type=Path)
    compare.add_argument("right", type=Path)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        if args.command == "catalog":
            if args.refresh:
                refresh_catalog(root)
            rows = [row for row in all_experiments(root) if args.query.casefold() in json.dumps(row, ensure_ascii=False).casefold()]
            for row in rows:
                print(f"{row['id']}\t{'可运行' if row['runnable'] else '历史报告'}\t{row['title']}")
            print(f"共 {len(rows)} 项。历史报告登记不等于已重新验证。")
        elif args.command == "show":
            record = next((row for row in all_experiments(root) if row["id"] == args.id), None)
            if record is None:
                raise ValueError(f"没有找到实验 {args.id}")
            paths = completed_runs(root, valid_id(args.id))
            print(json.dumps({**record, "latestRun": str(paths[0]) if paths else None}, ensure_ascii=False, indent=2))
        elif args.command == "new":
            print(create_experiment(root, args.id, args.title, args.hypothesis, args.dataset))
        elif args.command in {"run", "revalidate"}:
            if bool(args.id) == bool(args.config):
                raise ValueError("请指定实验编号或 --config，二者选一")
            config = (root / args.config).resolve() if args.config else experiment_config(root, valid_id(args.id))
            result = run_experiment(root, config, fresh=args.fresh, verify_data=args.verify_data)
            print("复用已有结果" if result["reused"] else "已生成独立运行")
            print(json.dumps(result, ensure_ascii=False, indent=2))
            print(f"报告：{result['path']}/report.md")
        elif args.command == "runs":
            for path in completed_runs(root, valid_id(args.id)):
                print(path)
        elif args.command == "compare":
            print(json.dumps(compare_runs(root / args.left, root / args.right), ensure_ascii=False, indent=2))
    except (ValueError, OSError, KeyError) as exc:
        parser.exit(2, f"研究命令失败：{exc}\n")
    return 0

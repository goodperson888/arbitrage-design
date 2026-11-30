"""Historical T/E discovery without moving or rewriting original research."""
from __future__ import annotations

import json
from pathlib import Path
import re

ID_PATTERN = re.compile(r"[A-Z][A-Za-z0-9_-]{1,79}\Z")


def valid_id(value: str) -> str:
    if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
        raise ValueError("实验编号必须以大写字母开头，只含字母、数字、下划线或短横线")
    return value


def historical_catalog(root: Path) -> dict:
    index = root / "docs/研究测试总索引.md"
    records = []
    for line in index.read_text(encoding="utf-8").splitlines():
        if not re.match(r"\| T\d+ \|", line):
            continue
        fields = [cell.strip() for cell in line.split("|")[1:-1]]
        if len(fields) != 6:
            raise ValueError(f"无法解析历史索引行: {fields[0]}")
        links = []
        for label, target in re.findall(r"\[([^]]+)\]\(([^)]+)\)", fields[5]):
            path = (index.parent / target).resolve()
            links.append({"title": label, "path": str(path.relative_to(root.resolve())),
                          "exists": path.is_file()})
        records.append(dict(zip(("id", "title", "scope", "dataset", "status"), fields[:5])) |
                       {"reports": links, "aliases": sorted({f"E{int(n)}" for n in re.findall(r"(?i)(?<![a-z0-9])e(\d+)(?!\d)", line)},
                                                            key=lambda value: int(value[1:])),
                        "origin": "historical-index", "runnable": False})
    # T075 was linked in the introductory prose but omitted from its table.
    known = {r["id"] for r in records}
    for label, target in re.findall(r"\[([^]]+)\]\(([^)]+)\)", index.read_text(encoding="utf-8")):
        match = re.match(r"(T\d{3})", label)
        if not match or match[1] in known:
            continue
        path = (index.parent / target).resolve()
        records.append({"id": match[1], "title": label, "scope": "见原报告",
                        "dataset": "见原报告", "status": "历史索引正文引用，未重新验证",
                        "reports": [{"title": label, "path": str(path.relative_to(root.resolve())),
                                     "exists": path.is_file()}], "aliases": [],
                        "origin": "historical-prose", "runnable": False})
        known.add(match[1])
    return {"schema_version": 1, "source": "docs/研究测试总索引.md",
            "experiments": sorted(records, key=lambda r: r["id"])}


def refresh_catalog(root: Path) -> dict:
    catalog = historical_catalog(root)
    path = root / "experiments/catalog.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return catalog


def all_experiments(root: Path) -> list[dict]:
    path = root / "experiments/catalog.json"
    catalog = json.loads(path.read_text(encoding="utf-8")) if path.exists() else historical_catalog(root)
    records = {row["id"]: row for row in catalog["experiments"]}
    for config in sorted((root / "experiments").glob("*/config.json")):
        raw = json.loads(config.read_text(encoding="utf-8"))
        eid = valid_id(raw["id"])
        records[eid] = {**records.get(eid, {}), "id": eid, "title": raw["title"],
                        "config": str(config.relative_to(root)), "runnable": True,
                        "status": "已配置，可运行；结论见独立运行报告"}
    return sorted(records.values(), key=lambda r: r["id"])


def experiment_config(root: Path, identifier: str) -> Path:
    for record in all_experiments(root):
        if record["id"] == identifier and record.get("config"):
            return root / record["config"]
    raise ValueError(f"{identifier} 尚无统一运行配置；可用 show 查看原报告及原脚本说明")

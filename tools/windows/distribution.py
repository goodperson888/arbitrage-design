"""Explicit first-party file boundary for the customer Windows package."""
from __future__ import annotations

from pathlib import Path, PurePosixPath


# New documentation, analysis scripts and development tools are excluded by
# default. Runtime entry points and their non-package dependencies are explicit.
FILES = {
    name: name for name in (
        "开启.cmd", "仅开启纸上策略.cmd", "停止.cmd", "校对纸上数据.cmd",
        "tools/windows/Arbitrage.cmd", "tools/windows/launch.ps1",
        "tools/windows/manager.py", "tools/windows/runtime_setup.py",
        "tools/windows/console_session.py",
        "tools/windows/package_layout.py", "tools/windows/requirements.txt",
        "tools/windows/runtime-spec.json", "tools/windows/verify_runtime.py",
        "arbitrage-research/scripts/monitor/run_research_paper_monitor.py",
        "arbitrage-research/scripts/monitor/inspect_paper_market.py",
        "arbitrage-research/scripts/maintenance/audit_orderbook_updates.py",
        "arbitrage-research/scripts/monitor/run_cross_market_5m_validation.py",
        "arbitrage-research/scripts/monitor/run_cross_market_15m_validation.py",
        "arbitrage-research/scripts/monitor/run_gate_direct_monitor.mjs",
        "arbitrage-research/scripts/monitor/run_gate_low_frequency_monitor.mjs",
        "arbitrage-research/configs/research/live_paper_monitor_v1.json",
        "arbitrage-research/configs/research/paper_batches_v1.json",
        "arbitrage-research/src/arb_research/live/candidates/inventory_registry.json",
        "arbitrage-research/src/arb_research/live/candidates/t121.json",
        "arbitrage-research/src/arb_research/live/candidates/new_methods_registry.py",
        "arbitrage-research/src/arb_research/live/static/vendor/echarts-5.6.0.min.js",
        "arbitrage-research/src/arb_research/live/static/vendor/echarts-LICENSE.txt",
        "arbitrage-research/configs/research/cross_market_5m_validation_v1.json",
        "arbitrage-research/configs/research/cross_market_15m_validation_v1.json",
        "arbitrage-research/configs/research/T123_strategy_candidates.csv.xz",
    )
}
FILES["tools/windows/customer-guide.md"] = "使用说明.md"
# Shared transitive imports of the monitor, depth simulator and collectors.
# No broad package-root rule: new offline research stays out automatically.
for module in (
    '__init__', 'backtest', 'clock_diagnostics', 'fees', 'io', 'market_clock',
    'models', 'orderbook', 'platform_io', 'runtime_control', 'strategy',
    'cross_market/__init__', 'cross_market/collectors', 'cross_market/state',
    'execution/__init__', 'execution/venue_fok', 'execution/principal_fok',
    'execution_telemetry/__init__', 'execution_telemetry/contract',
    'execution_telemetry/storage', 'execution_telemetry/observer',
    'experiments/__init__', 'experiments/candidate_stress',
    'experiments/experiment_config', 'experiments/experiment_manager',
    'experiments/experiment_result', 'experiments/orderbook_depth', 'experiments/parameter_sweep',
):
    name = f'arbitrage-research/src/arb_research/{module}.py'
    FILES[name] = name
SOURCE_ROOTS = tuple(PurePosixPath(name) for name in (
    "arbitrage-research/src/arb_research/live",
    "arbitrage-research/src/arb_research/portable_strategy",
))
SOURCE_SUFFIXES = {".py", ".html", ".css", ".js"}
FORBIDDEN_PARTS = {
    "data", "runs", "node_modules", ".venv", "__pycache__", ".git",
    "logs", ".license-private",
}


def select_files(names: list[str]) -> list[tuple[str, str]]:
    selected = []
    for name in filter(None, names):
        relative = PurePosixPath(name)
        if (relative.is_absolute() or ".." in relative.parts or "\\" in name
                or ":" in name or relative.as_posix() != name):
            raise ValueError(f"Unsafe distribution source: {name}")
        if any(part in FORBIDDEN_PARTS for part in relative.parts):
            raise ValueError(f"Unexpected private/generated file in Git index: {name}")
        if ((relative.name.startswith(".env") and relative.name != ".env.example")
                or relative.suffix in {".pem", ".key", ".pfx", ".p12"}):
            raise ValueError(f"Unexpected credential file: {name}")
        if name in {'arbitrage-research/src/arb_research/live/combinations.py',
                    'arbitrage-research/src/arb_research/live/static/combinations.js'}:
            continue  # Exhaustive comparisons are only used by offline benchmarks.
        if name in FILES:
            selected.append((name, FILES[name]))
        elif (any(relative.is_relative_to(root) for root in SOURCE_ROOTS)
                and relative.suffix in SOURCE_SUFFIXES
                and not {"tests", "docs", "design-system"}.intersection(relative.parts)):
            selected.append((name, name))
    missing = FILES.keys() - {source for source, _ in selected}
    if missing:
        raise ValueError(f"Missing required distribution files: {sorted(missing)}")
    if len({target for _, target in selected}) != len(selected):
        raise ValueError("Duplicate distribution target")
    return sorted(selected)


def copy_application(root: Path, target: Path, names: list[str]) -> dict:
    import shutil

    selected = select_files(names)
    # Check all sources before copying anything, including parent symlinks.
    for source_name, _ in selected:
        source = root / source_name
        if (any(parent.is_symlink() for parent in (source, *source.parents))
                or not source.is_file()):
            raise ValueError(f"Missing source or source link: {source_name}")
    for source_name, target_name in selected:
        destination = target / target_name
        if destination.exists():
            raise ValueError(f"Refusing to overwrite distribution file: {target_name}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / source_name, destination)
    return {"schemaVersion": 1, "files": [name for _, name in selected],
            "keptFiles": len(selected), "omittedFiles": len(list(filter(None, names))) - len(selected)}

import importlib.util
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("windows_distribution", ROOT / "tools/windows/distribution.py")
distribution = importlib.util.module_from_spec(spec)
spec.loader.exec_module(distribution)


def test_customer_boundary_excludes_current_and_future_research_documents():
    names = list(distribution.FILES) + [
        "00-总设计文档.md", "README.md", "docs/Windows部署与数据迁移.md",
        "arbitrage-research/docs/new-private-research.md",
        "arbitrage-live/design-system/console/MASTER.md",
        "arbitrage-research/scripts/analysis/new_strategy.py",
        "arbitrage-research/configs/research/new_experiment.json",
        "arbitrage-research/experiments/catalog.json",
        "arbitrage-research/experiments/BASELINE_MATURE/config.json",
        "arbitrage-research/experiments/T071_D1_REPLAY/README.md",
        "arbitrage-research/arb-study",
        "tools/windows/build.py", "tools/windows/requirements-test.txt",
        "arbitrage-research/src/arb_research/new-design.md",
        "arbitrage-research/src/arb_research/docs/design.py",
        "arbitrage-research/src/arb_research/tests/test_new.py",
        "arbitrage-research/src/arb_research/research/unneeded_research.py",
        "arbitrage-research/src/arb_research/experiments/new_experiment.py",
        "arbitrage-research/src/arb_research/execution/unneeded_research.py",
        "arbitrage-research/src/arb_research/live/dashboard.py",
        "arbitrage-research/src/arb_research/live/static/monitor.js",
        "arbitrage-live/src/live_trader/cli.py",
        "arbitrage-live/config/venue.json",
        "arbitrage-realtime/web/index.html",
        "arbitrage-realtime/src/realtime_probability/web.py",
    ]
    selected = dict(distribution.select_files(names))
    assert set(selected) == set(distribution.FILES) | {
        "arbitrage-research/src/arb_research/live/dashboard.py",
        "arbitrage-research/src/arb_research/live/static/monitor.js",
    }
    assert [target for target in selected.values() if target.endswith(".md")] == ["使用说明.md"]


def test_missing_runtime_entry_point_aborts():
    names = list(distribution.FILES)
    names.remove("arbitrage-research/scripts/monitor/run_gate_low_frequency_monitor.mjs")
    with pytest.raises(ValueError, match="Missing required"):
        distribution.select_files(names)


@pytest.mark.parametrize("name", ["../escape.py", "/absolute.py", "tools\\escape.py",
                                  "arbitrage-live/.env", "secret.key", "data/history.json"])
def test_unsafe_index_entries_are_rejected_even_outside_allowlist(name):
    with pytest.raises(ValueError):
        distribution.select_files(list(distribution.FILES) + [name])


def test_application_copy_from_actual_repository_preserves_sources(tmp_path):
    # Include new source files before staging/committing, as well as tracked files.
    names = subprocess.check_output(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                                    cwd=ROOT).decode().split("\0")
    names = sorted(set(filter(None, names)) | set(distribution.FILES))
    original = (ROOT / "00-总设计文档.md").read_bytes()
    app = tmp_path / "customer"
    report = distribution.copy_application(ROOT, app, names)
    actual = {path.relative_to(app).as_posix() for path in app.rglob("*") if path.is_file()}
    assert actual == set(report["files"])
    assert report["keptFiles"] == len(actual)
    assert report["omittedFiles"] > 200
    assert {name for name in actual if name.endswith(".md")} == {"使用说明.md"}
    assert (app / "使用说明.md").read_bytes() == (ROOT / "tools/windows/customer-guide.md").read_bytes()
    assert not (app / "arbitrage-research/configs/research/T123_strategy_candidates.csv.xz").exists()
    assert (app / 'arbitrage-research/src/arb_research/live/candidates/t123.json').is_file()
    for path in ('candidates/gap_paths.py', 'static/gap-paths.js', 'static/clock-detail.js'):
        assert (app / 'arbitrage-research/src/arb_research/live' / path).is_file()
    assert (app / 'arbitrage-research/src/arb_research/live/candidates/clock_engine.py').is_file()
    assert not (app / "arbitrage-research/outputs/T123/T123_分类候选_两延迟交集.csv").exists()
    assert (ROOT / "00-总设计文档.md").read_bytes() == original
    assert not (app / 'arbitrage-live').exists()
    assert not (app / 'arbitrage-realtime').exists()
    for page in ("arbitrage-research/src/arb_research/live/static/index.html",):
        assert b"<html" in (app / page).read_bytes().lower()
    # The packaged live inventory is independent of local research outputs.
    import os
    import sys
    env = {**os.environ, "PYTHONPATH": str(app / "arbitrage-research/src")}
    result = subprocess.check_output([sys.executable, "-c",
        "from arb_research.live.candidates.inventory import REGISTRY; print(len(REGISTRY['strategies']))"],
        cwd=app, env=env, text=True)
    assert result.strip() == "81"
    # The customer copy contains the exact same portable runtime, even without
    # the development checkout or research dependencies on its import path.
    from arb_research.portable_strategy.bundle import HASHED_RUNTIME_FILES, runtime_descriptor
    core_path = app / "arbitrage-research/src/arb_research/portable_strategy"
    assert all((core_path / name).is_file() for name in HASHED_RUNTIME_FILES)
    packaged_hash = subprocess.check_output([sys.executable, "-I", "-S", "-c",
        "import sys; sys.path.insert(0,sys.argv[1]); from arb_research.portable_strategy.bundle import runtime_descriptor; print(runtime_descriptor()['sourceHash'])",
        str(app / "arbitrage-research/src")], cwd=app, text=True)
    assert packaged_hash.strip() == runtime_descriptor()["sourceHash"]
    # Disable editable-import hooks and the developer checkout entirely: a
    # missing transitive runtime module must fail here, before packaging.
    import sysconfig
    subprocess.run([sys.executable, '-I', '-S', '-c',
        'import sys; sys.path[:0]=sys.argv[1:]; '
        'from arb_research.live import dashboard, strategy_monitor, cross_market_validation, book_audit; '
        'from arb_research.live.candidates import batches; '
        'from arb_research.live.candidates import venue_engine, execution_metadata; '
        'from arb_research.live.startup import StartupDashboard',
        str(app / 'arbitrage-research/src'), sysconfig.get_paths()['purelib']],
        cwd=app, check=True)
    assert (app / "arbitrage-research/src/arb_research/live/static/inventory.js").is_file()
    for name in ('combinations.py', 'static/combinations.js'):
        assert not (app / 'arbitrage-research/src/arb_research/live' / name).exists()
    for name in ('partner_service.py', 'legacy_pair_cache.py', 'pair_performance.py', 'static/partners.js',
                 "data_hub/service.py", "data_hub/registry.py", "data_hub/http.py",
                 "static/data-hub.js", "static/data-hub.css"):
        assert (app / "arbitrage-research/src/arb_research/live" / name).is_file()
    # Every Python package and static resource is available at the same path.
    for source, target in distribution.select_files(names):
        assert (app / target).read_bytes() == (ROOT / source).read_bytes()


def test_link_source_aborts_before_copying(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    for name in distribution.FILES:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("example", encoding="utf-8")
    link = source / "arbitrage-research/src/arb_research/live/linked.py"
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(source / "开启.cmd")
    except OSError:
        pytest.skip("Symlink privilege not available")
    with pytest.raises(ValueError, match="source link"):
        distribution.copy_application(source, tmp_path / "target", list(distribution.FILES) + [link.relative_to(source).as_posix()])
    assert not (tmp_path / "target").exists()

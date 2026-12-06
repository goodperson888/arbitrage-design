"""Data-only export must freeze rules without carrying simulated account state."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from arb_research.live.candidates.inventory import FINGERPRINT, REGISTRY
from arb_research.portable_strategy.bundle import (
    BundleValidationError, HASHED_RUNTIME_FILES, MAX_BUNDLE_BYTES, build_bundle,
    canonical_json, load_bundle, runtime_descriptor, validate_bundle,
)


def build(spec=None, sizing="fixed"):
    return build_bundle(spec or REGISTRY["strategies"][0], source="inventory", account_id="account:fixed",
                        registry_fingerprint=FINGERPRINT, definition_version="T087-v1", sizing=sizing,
                        created_at="2026-12-06T00:00:00Z")


def rehash(bundle):
    bundle["definitionHash"] = hashlib.sha256(canonical_json({k: bundle[k] for k in ("runtime", "strategy", "sizing")})).hexdigest()
    bundle["contentHash"] = hashlib.sha256(canonical_json({k: v for k, v in bundle.items() if k != "contentHash"})).hexdigest()
    return bundle


def test_all_81_both_sizings_round_trip_preserving_every_execution_parameter():
    originals = deepcopy(REGISTRY)
    for spec in REGISTRY["strategies"]:
        for sizing in ("fixed", "martin11"):
            bundle = build(spec, sizing)
            assert load_bundle(canonical_json(bundle)) == bundle
            definition = bundle["strategy"]["definition"]
            assert all(value == spec[key] for key, value in definition.items())
            assert not set(definition) & {"historical", "classification", "study", "variant", "group"}
            assert bundle["provenance"]["registryFingerprint"] == FINGERPRINT
            assert len(canonical_json(bundle)) < 4096
            assert bundle["sizing"]["maxLevels"] == (11 if sizing == "martin11" else 1)
    assert REGISTRY == originals


def test_sizing_changes_hash_and_clone_does_not_mutate_source():
    fixed, martin = build(), build(sizing="martin11")
    assert fixed["definitionHash"] != martin["definitionHash"]
    clone = validate_bundle(fixed)
    clone["strategy"]["definition"]["askMin"] = 0
    assert fixed["strategy"]["definition"]["askMin"] == .3


@pytest.mark.parametrize("mode,spot", [("F", False), ("window", False), ("engulfing", False),
                                      ("D1", True), ("A7", True), ("S13", True)])
def test_dependencies_are_derived_from_actual_rule(mode, spot):
    spec = next(row for row in REGISTRY["strategies"] if row["mode"] == mode)
    feeds = build(spec)["requiredData"]["feeds"]
    assert ("binance_spot" in feeds) is spot
    assert "binance_closed_klines" in feeds and "clock_sync" in feeds


def test_runtime_hash_covers_candle_triggers_and_exact_shared_source():
    from arb_research.portable_strategy import bundle as module
    digest = hashlib.sha256()
    assert "candles.py" in HASHED_RUNTIME_FILES and "bundle.py" in HASHED_RUNTIME_FILES
    for name in HASHED_RUNTIME_FILES:
        data = Path(module.__file__).with_name(name).read_bytes()
        digest.update(name.encode() + b"\0" + str(len(data)).encode() + b"\0" + data)
    assert runtime_descriptor()["sourceHash"] == digest.hexdigest()


def test_trusted_runtime_can_import_without_any_research_dependencies():
    source = str(Path(__file__).resolve().parents[1] / "src")
    code = "import sys; sys.path.insert(0,sys.argv[1]); from arb_research.portable_strategy import runtime, features; from arb_research.portable_strategy.bundle import runtime_descriptor; assert runtime_descriptor()['apiVersion']==1; assert not any(n.startswith(('httpx','requests','pyarrow','arb_research.live','arb_research.evaluation')) for n in sys.modules)"
    result = subprocess.run([sys.executable, "-I", "-S", "-c", code, source], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("path,value", [(("schemaVersion",), True), (("unknown",), 1),
    (("runtime", "version"), "9.0.0"), (("runtime", "sourceHash"), "0" * 64),
    (("strategy", "definition", "threshold"), 2), (("strategy", "definition", "askMax"), .85),
    (("strategy", "definition", "strictCap"), 1), (("strategy", "definition", "period"), True),
    (("strategy", "definition", "emaMinutes"), 5), (("strategy", "definition", "factor"), 99),
    (("strategy", "id"), "other"), (("sizing", "baseAmount"), "5"),
    (("requiredData", "feeds"), []), (("executionReference", "feeRate"), "0"),
    (("createdAt",), "2026-12-06T08:00:00+08:00"), (("provenance", "source"), "../secrets"),
    (("provenance", "source"), "legacy"), (("provenance", "registryFingerprint"), "x")])
def test_rehashed_unsupported_fields_still_rejected(path, value):
    bundle = build()
    target = bundle
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(BundleValidationError):
        validate_bundle(rehash(bundle))


def test_tampering_any_field_without_rehash_is_rejected():
    bundle = build()
    bundle["strategy"]["definition"]["minRemaining"] = 31
    with pytest.raises(BundleValidationError, match="哈希"):
        validate_bundle(bundle)
    bundle = build()
    bundle["createdAt"] = "2026-12-05T00:00:00Z"
    with pytest.raises(BundleValidationError, match="哈希"):
        validate_bundle(bundle)


@pytest.mark.parametrize("raw", [b'{"schemaVersion":1,"schemaVersion":1}', b'{"a":{"b":1,"b":2}}',
    b'{"a":NaN}', b'{"a":Infinity}', b'{"a":1e1000}', b'\xff', b'[]', b'null',
    b'[' * 1200, b' ' * (MAX_BUNDLE_BYTES + 1)])
def test_invalid_or_unbounded_json_rejected(raw):
    with pytest.raises(BundleValidationError):
        load_bundle(raw)


def test_unimplemented_threshold_and_future_source_parameters_cannot_silently_export():
    spec = deepcopy(next(s for s in REGISTRY["strategies"] if s["mode"] == "window"))
    spec["threshold"] = 8
    with pytest.raises(BundleValidationError, match="1至7"):
        build(spec)
    spec = deepcopy(REGISTRY["strategies"][0])
    spec["newEntryFilter"] = .1
    with pytest.raises(BundleValidationError, match="未适配字段"):
        build(spec)


def test_research_display_content_never_leaks_into_bundle():
    spec = deepcopy(REGISTRY["strategies"][0])
    spec["historical"] = {"privateNote": "not-exported", "balance": 500, "step": 10}
    text = canonical_json(build(spec)).decode()
    assert all(value not in text for value in ("not-exported", "privateNote", '"balance"', '"step"'))

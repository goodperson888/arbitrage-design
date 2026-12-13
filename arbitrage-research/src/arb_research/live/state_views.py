"""Lightweight public projections; historical state remains in original files."""
import json
from pathlib import Path


VIEWS = {"overview", "inventory", "candidates", "full"}
BATCH_METADATA = ("batchId", "label", "executionDelayMs", "executionGroupId", "definitionVersion",
                  "fingerprint", "version", "enabled", "failure", "runtimeError", "observedAtUs",
                  "comparisonAccounts", "executionProfile", "executionPolicy", "executionMetadata",
                  "executionModelVersion", "exportSupported", "exportDisabledReason",
                  "retryPolicy", "retryPolicyLabel", "retryIdentity", "opportunityGroup")


def project_state(state, view="overview", source="inventory"):
    if view not in VIEWS:
        raise ValueError("不支持的页面状态范围")
    if view == "full":
        return state
    result = {key: value for key, value in state.items()
              if key not in {"candidates", "candidateInventory", "paperBatches"}}
    batches = state.get("paperBatches", {})
    result["paperBatches"] = {**{key: value for key, value in batches.items() if key != "batches"},
        "batches": [{key: value for key, value in batch.items() if key in BATCH_METADATA}
                    for batch in batches.get("batches", [])]}
    if view == "candidates":
        result["candidates"] = state.get("candidates", {})
    elif view == "inventory":
        if source == "inventory":
            result["candidateInventory"] = state.get("candidateInventory", {})
        else:
            for index, batch in enumerate(batches.get("batches", [])):
                if batch.get("batchId") == source:
                    result["paperBatches"]["batches"][index] = batch
                    break
            else:
                raise ValueError("未配置该观察批次")
    result["stateView"] = dict(view=view, source=source)
    return result


def previous_overview(directory: Path):
    """Previous display totals are labelled stale and never enable execution."""
    try:
        path = Path(directory) / "state/latest.json"
        if path.is_symlink() or path.stat().st_size > 8 * 1024 * 1024:
            return {}
        state = project_state(json.loads(path.read_bytes()))
        state["previousSnapshotAtUs"] = state.get("generatedAtUs")
        # A previous market/order-book must not look executable after restart.
        state.update(market=None, recentSignals=[], recentPaperEvents=[], openPositions=[])
        state.pop("gateMonitor", None)
        return state
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}

"""Lightweight public projections; historical state remains in original files."""
import json
from pathlib import Path

from ..execution import principal_fok


VIEWS = {"overview", "inventory", "candidates", "full"}
BATCH_METADATA = ("batchId", "label", "executionDelayMs", "executionGroupId", "definitionVersion",
                  "fingerprint", "version", "enabled", "failure", "runtimeError", "observedAtUs",
                  "comparisonAccounts", "executionProfile", "executionPolicy", "executionMetadata",
                  "executionModelVersion", "exportSupported", "exportDisabledReason",
                  "retryPolicy", "retryPolicyLabel", "retryIdentity", "opportunityGroup", "bookPolicy")


def execution_method(batch):
    if batch.get('bookPolicy') == 'paper-rest-fok-v1':
        return 'reserve'
    if batch.get('executionProfile'):
        prefix = 'principal-' if batch['executionProfile'] == principal_fok.PROFILE else ''
        return prefix + (batch.get('retryPolicy') or 'fok')
    return 'slow' if batch.get('executionDelayMs') == 1000 else 'base'


def _ranking(batch, method, sizing, expanded):
    """Project published snapshots. No journal, analytics or raw book reads."""
    selected = execution_method(batch) == method
    result = {k: v for k, v in batch.items() if k in BATCH_METADATA or k in (
        'groups', 'coverage', 'firstRecordedUs', 'indicators', 'featureCoverage', 'newFamily')}
    if 'accounts' not in batch:
        return result
    rows, detailed = [], set()
    for a in batch['accounts']:
        if a['sizing'] != sizing:
            continue
        if a['rule'] in expanded:
            if selected:
                rows.append(a)
                detailed.add(a['id'])
            else:
                rows.append({k: a[k] for k in ('rule', 'sizing', 'startedUs', 'fills', 'wins', 'losses',
                    'pnl', 'maxDrawdown', 'maxLossStreak', 'noFills', 'lastExecutionRejection',
                    'rejectionCounts', 'conditionalFills', 'retryStats', 'reason') if k in a})
        elif selected:
            row = {k: a[k] for k in ('id', 'rule', 'name', 'group', 'sizing', 'startedUs', 'initialCapital',
                'capLossCycles', 'cash', 'stopped', 'failureStopped', 'fills', 'wins', 'losses', 'winRate',
                'pnl', 'completedPnl', 'completedRounds', 'gapPnl', 'unfinishedPnl', 'maxDrawdown',
                'maxSegmentLossStreak', 'maxLossStreak', 'lossStreak', 'gapRounds', 'negativeWinCycles',
                'cycleTrades', 'nextBudget', 'maxBudget', 'noFills', 'reason', 'gapPair',
                'rejectionCounts', 'conditionalFills', 'lastExecutionRejection', 'retryStats') if k in a}
            row['pending'] = bool(a.get('pending'))
            if a.get('position'):
                row['position'] = {k: a['position'].get(k) for k in ('side', 'cost')}
            rows.append(row)
    if selected:
        result['accounts'] = rows
        result['definitions'] = [d if d['id'] in expanded else {k: d[k] for k in (
            'id', 'group', 'classification', 'askMin', 'askMax', 'minRemaining', 'maxRemaining') if k in d}
            for d in batch.get('definitions', ())]
        result['recentEvents'] = [e for e in batch.get('recentEvents', ()) if e.get('accountId') in detailed]
    elif rows:
        result['comparisonAccounts'] = rows
    return result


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
        if source.startswith('rank:'):
            _, method, sizing, rules = source.split(':', 3)
            if method not in ('base', 'slow', 'fok', 'continuous', 'resume', 'reserve',
                              'principal-fok', 'principal-continuous', 'principal-resume') or sizing not in ('fixed', 'martin11'):
                raise ValueError('无效的执行方式或金额模式')
            expanded = set(rules.split(',')) if rules else set()
            result['candidateInventory'] = _ranking(state.get('candidateInventory', {}), method, sizing, expanded)
            result['paperBatches']['batches'] = [_ranking(b, method, sizing, expanded)
                                                  for b in batches.get('batches', ())]
        elif source == "inventory":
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

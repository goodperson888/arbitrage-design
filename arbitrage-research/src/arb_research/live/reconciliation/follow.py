"""Bounded v1 follow evidence. Only project facts, never reconstruct a trade."""
import re

ROUND = 300_000_000
OUTCOMES = ('filled', 'partial', 'fok_zero', 'local_blocked', 'rejected', 'pending', 'no_order_observed', 'unknown')
TIMES = ('resolvedUs', 'availableUs', 'labelReceivedUs')
EVIDENCE = ('decisionSnapshot', 'submissionSnapshot', 'entryMotion', 'accountState', 'executionTiming',
            'decision', 'book', 'beforeWindow', 'afterWindow', 'definitionHash', 'contentHash', 'sourceHash',
            'configHash', 'amountMode', 'initialCapital', 'decisionTrace', 'bookSummary', 'riskReasons', 'wouldSend', 'blockReason')


def valid(value):
    return type(value) is int and 0 < value < 2**53


def follow(raw, start=None, at=None, lower=None):
    if not isinstance(raw, dict) or type(raw.get('version')) is not int or raw['version'] != 1:
        return {}
    start = start if valid(start) else None
    at = at if valid(at) else None
    result = {}
    target, end = raw.get('windowStartUs'), raw.get('windowEndUs')
    index, horizon = raw.get('roundIndex'), raw.get('horizon')
    if (valid(index) and (target is None or valid(target) and (not start or target+(index-1)*ROUND == start))
            and (horizon is None or type(horizon) is int and (horizon == 0 or index <= horizon < 2**53))
            and (end is None or valid(end) and (not start or end > start) and horizon != 0 and
                 (not target or not horizon or end == target+horizon*ROUND))):
        result.update({k: raw[k] for k in ('windowStartUs','windowEndUs','roundIndex','horizon') if valid(raw.get(k))})
        if horizon == 0:
            result['horizon'] = 0
    if valid(raw.get('availableUs')):
        result['availableUs'] = raw['availableUs']
    prior = raw.get('previousMarketStartUs')
    if valid(prior) and (not start or prior+ROUND == start) and (not lower or prior >= lower and at):
        result['previousMarketStartUs'] = prior
        if raw.get('previousOutcome') in OUTCOMES:
            result['previousOutcome'] = raw['previousOutcome']
        for k in ('previousResolvedUs','previousAvailableUs'):
            if valid(raw.get(k)) and prior+ROUND <= raw[k] and (not at or raw[k] <= at):
                result[k] = raw[k]
    waits = raw.get('waits')
    if isinstance(waits, dict):
        keys = ('positionUs','settlementUs','walletUs','sampledUs','segments')
        w = {k: waits[k] for k in keys if k in waits}
        bound = at-start if valid(start) and valid(at) else ROUND
        if (w and all(type(x) is int and x >= 0 for x in w.values()) and 1 <= w.get('segments',1) <= 201
                and sum(w.get(k,0) for k in keys[:3]) <= w.get('sampledUs',bound) <= bound <= ROUND):
            result['waits'] = w
    return dict(version=1, **result) if result else {}


def context(raw, start=None, at=None, lower=None):
    if not isinstance(raw, dict):
        return {}
    result = {}
    if raw.get('policyVersion') == 2:
        result['policyVersion'] = 2
    if type(raw.get('allowDifferentRuntimeConfig')) is bool:
        result['allowDifferentRuntimeConfig'] = raw['allowDifferentRuntimeConfig']
    runtime = raw.get('runtime')
    if isinstance(runtime, dict):
        fields = {'mode': ('live','paper','observe'), 'sizing': ('fixed','martin11'),
                  'amountMode': ('principal','budget','total','fee_inclusive')}
        clean = {k: runtime[k] for k,options in fields.items() if runtime.get(k) in options}
        if type(runtime.get('step')) is int and 0 <= runtime['step'] <= 999:
            clean['step'] = runtime['step']
        for k in ('initialCapital','budget','cap'):
            if re.fullmatch(r'(?:[0-9]{1,16}(?:\.[0-9]{1,32})?|\.[0-9]{1,32})',str(runtime.get(k))):
                clean[k] = runtime[k]
        result['runtime'] = clean
    hashes = raw.get('strategyBundle')
    if isinstance(hashes,dict):
        # Configuration is checked internally, never exported as an instance identifier.
        result['strategyBundle'] = {k:hashes[k] for k in ('contentHash','definitionHash','sourceHash')
                                    if isinstance(hashes.get(k),str) and re.fullmatch('[a-f0-9]{64}',hashes[k])}
    e = raw.get('evidence')
    if isinstance(e, dict):
        clean = {k:e[k] for k in ('windowBeforeUs','windowAfterUs') if valid(e.get(k))}
        if e.get('mode') == 'candidate_window':
            clean['mode'] = 'candidate_window'
        if e.get('coverage') in ('bounded_snapshot','unavailable','partial'):
            clean['coverage'] = e['coverage']
        if type(e.get('networkRequestsAdded')) is bool:
            clean['networkRequestsAdded'] = e['networkRequestsAdded']
        for k in ('present','missing'):
            if isinstance(e.get(k),list):
                clean[k] = [v for v in e[k][:32] if v in EVIDENCE]
            elif isinstance(e.get(k),dict):
                clean[k] = {n:e[k][n] for n in EVIDENCE if type(e[k].get(n)) is bool}
        result['evidence'] = clean
    if info := follow(raw.get('follow'),start,at,lower):
        result['follow'] = info
    return result


def reason_evidence(value):
    if not isinstance(value, dict):
        return {}
    clean = {k:value[k] for k in ('available','matched') if type(value.get(k)) is bool}
    if type(value.get('inputCount')) is int and 0 <= value['inputCount'] <= 100000:
        clean['inputCount'] = value['inputCount']
    return clean

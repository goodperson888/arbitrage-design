"""Conservative one-to-one evidence matching; absent evidence is never a loss."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation
import hashlib
import json

from .follow import TIMES, context, reason_evidence, valid
from .order_evidence import LOCAL, VENUE, event_reasons, project


LABELS = dict(matched="已配对", paper_only="仅纸上记录", live_only="仅实盘记录", ambiguous="多条证据，无法唯一配对",
              pending="等待订单确认或结算", account_mismatch="预算、档位或策略定义不同", insufficient_evidence="证据不足")
DETAIL_LABELS = dict(
    budget_mismatch="预算不同",
    step_mismatch="倍投档位不同",
    initial_capital_mismatch="初始分配不同",
    strategy_hash_mismatch="策略/核心哈希不同",
    live_pre_sign_blocked="实盘签名前拦截",
    live_pre_send_blocked="发送前拦截",
    live_prepare_blocked="本地准备订单失败",
    live_risk_blocked="本地风控拦截",
    live_venue_rejected="平台拒绝",
    live_reject_unknown="拒绝阶段证据不足",
    live_fok_zero_fill="平台FOK零成交",
    live_unknown="UNKNOWN未确认",
    paper_only="纸上仅记录",
    live_only="实盘仅记录",
)
MONEY = ("budget", "initialCapital", "quantity", "vwap", "fee", "cost", "pnl")
PENDING = {"INTENT", "PREPARED", "SUBMITTING", "UNKNOWN", "ACKNOWLEDGED", "PARTIAL", "OPEN"}


def number(value):
    try:
        value = Decimal(str(value))
        return value if value.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def numeric(value):
    value = number(value)
    return str(value) if value is not None else None


def stamp(value):
    value = number(value)
    return int(value) if value is not None and value >= 0 and value == value.to_integral_value() else None


def _id(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:24]


def market(raw=None, fallback=""):
    raw = raw if isinstance(raw, dict) else {}
    slug = str(raw.get("slug") or "")
    raw_id = str(raw.get("marketId") or fallback or "")
    if not slug and raw_id.startswith(("btc-", "eth-", "sol-", "xrp-")):
        slug = raw_id
    return dict(marketId=raw_id, slug=slug, conditionId=str(raw.get("conditionId") or ""),
                startUs=stamp(raw.get("startUs")), endUs=stamp(raw.get("endUs")),
                tokenByOutcome={key: str(value) for key, value in (raw.get("tokenByOutcome") or {}).items() if key in {"UP", "DOWN"}})


def _same_market(a, b):
    same_condition = bool(a.get("conditionId") and b.get("conditionId"))
    if same_condition and a["conditionId"] != b["conditionId"]:
        return False
    if a.get("slug") and b.get("slug") and a["slug"] != b["slug"]:
        return False
    for key in ("startUs", "endUs"):
        if a.get(key) is not None and b.get(key) is not None and a[key] != b[key]:
            return False
    for side in ("UP", "DOWN"):
        ta, tb = a.get("tokenByOutcome", {}).get(side), b.get("tokenByOutcome", {}).get(side)
        if ta and tb and ta != tb:
            return False
    return same_condition or bool(a.get("slug") and a["slug"] == b.get("slug"))


def paper_records(sources):
    groups = {}
    for source, events in sources.items():
        for event in events:
            account = event.get("account") or {}
            pending = account.get("position") or account.get("pending") or {}
            evidence = pending.get("comparisonEvidence") or event.get("comparisonEvidence") or {}
            m = market(pending.get("market") or evidence.get("market"), event.get("marketId", ""))
            side = str(event.get("side") or pending.get("side") or evidence.get("side") or "").upper()
            if not (side in {"UP", "DOWN"} and (m["slug"] or m["conditionId"])):
                continue
            account_id = str(event.get("accountId") or account.get("id") or "")
            fp = str(event.get("fingerprint") or "")
            key = (source, account_id, fp, m["slug"] or m["conditionId"], side)
            item = groups.setdefault(key, dict(source=source, paperAccountId=account_id, fingerprint=fp,
                strategyId=str(account.get("rule") or evidence.get("strategyId") or ""),
                sizing=str(account.get("sizing") or evidence.get("sizing") or ""), side=side, market=m,
                status="pending", decisionUs=None, executionUs=None, budget=None, step=None,
                initialCapital=numeric(event.get("_initialCapital")), quantity=None, vwap=None, fee=None,
                cost=None, pnl=None, decisionId="", definitionHash="", sourceHash="", _decisions=set(),
                _fills=set(), _settlements=set(), _ambiguous=False, _filled=False, _hasAttempt=False))
            if not _same_market(item["market"], m):
                item["_ambiguous"] = True
            if m["startUs"] is not None or m["conditionId"]:
                item["market"].update({k: v for k, v in m.items() if v not in (None, "")})
            if item["initialCapital"] is None:
                item["initialCapital"] = numeric(event.get("initialCapital", event.get("_initialCapital")))
            for name in ('move1', 'move3', 'move5', 'amountMode', 'cap', 'contentHash', 'configHash', 'comparisonContext',
                         'reasonEvidence', 'decisionTrace', 'bookSummary', 'riskReasons',
                         'wouldSend', 'blockReason'):
                value = event.get(name) or evidence.get(name)
                if value is not None:
                    item[name] = value
            decision = stamp(pending.get("decisionUs") or evidence.get("decisionUs"))
            if decision is not None:
                item["_decisions"].add(decision)
                item["decisionUs"] = min(item["_decisions"])
            for name in ("decisionId", "definitionHash", "sourceHash"):
                value = str(evidence.get(name) or pending.get(name) or event.get(name) or "")
                if value:
                    if item[name] and item[name] != value:
                        item["_ambiguous"] = True
                    item[name] = value
            kind = event.get("type")
            if kind in {"ATTEMPT", "FILLED"}:
                item["_hasAttempt"] = True
                for name in ("budget", "step"):
                    value = pending.get(name, event.get(name)) if name == "budget" else evidence.get(name, account.get(name))
                    if value is not None:
                        if item[name] is not None and number(item[name]) != number(value):
                            item["_ambiguous"] = True
                        item[name] = numeric(value) if name == "budget" else stamp(value)
            if kind == "FILLED":
                values = {name: numeric(event.get(name, pending.get(name))) for name in ("quantity", "vwap", "fee", "cost")}
                execution = stamp(pending.get("executionUs"))
                item["_fills"].add(tuple(values.values()) + (execution,))
                item.update(values, executionUs=execution, _filled=True)
                if item["status"] != "settled":
                    item["status"] = "filled"
            elif kind == "SETTLED":
                pnl = numeric(event.get("pnl"))
                item["_settlements"].add((pnl, event.get("winner"), event.get("won")))
                item.update(status="settled", pnl=pnl)
            elif kind in {"NO_FILL", "RESIZE_REJECTED"} and not item["_filled"]:
                item["status"] = "no_fill" if kind == "NO_FILL" else "rejected"
            item["_ambiguous"] |= len(item["_decisions"]) > 1 or len(item["_fills"]) > 1 or len(item["_settlements"]) > 1
    for item in groups.values():
        if item["_ambiguous"]:
            # Conflicting lines are not a license to pick the first/last recorded amount.
            item.update(status="unknown", budget=None, step=None, decisionUs=None, executionUs=None,
                        quantity=None, vwap=None, fee=None, cost=None, pnl=None)
    return list(groups.values())


def live_records(snapshot):
    bundles, instances = snapshot["bundles"], snapshot["instances"]
    metadata = []
    by_id = {}
    enabled = defaultdict(list)
    open_window = None
    for event in snapshot["events"]:
        details = event.get("details") or {}
        at = stamp(event.get("atUs"))
        kind = event.get("type")
        if kind in {"LIVE_PAUSED", "INSTANCE_STOPPED", "STRATEGY_ACTIVATED", "LIVE_ENABLED", "PROCESS_STARTED"} and open_window and at is not None:
            enabled[open_window[0]].append((open_window[1], at))
            open_window = None
        if kind == "LIVE_ENABLED" and details.get("instanceId") and at is not None:
            open_window = (str(details["instanceId"]), at)
    if open_window:
        enabled[open_window[0]].append((open_window[1], None))
    for key, inst in instances.items():
        bundle = bundles.get(inst.get("contentHash"), {})
        provenance = bundle.get("provenance") or {}
        strategy = bundle.get("strategy") or {}
        item = dict(instanceId=str(key), strategyId=str(strategy.get("id") or ""),
                    strategyName=str(strategy.get("name") or strategy.get("id") or "未知策略"),
                    sizing=str((bundle.get("sizing") or {}).get("mode") or ""),
                    source=str(provenance.get("source") or ""), paperAccountId=str(provenance.get("accountId") or ""),
                    createdUs=stamp(inst.get("createdUs")), fingerprint=str(provenance.get("registryFingerprint") or ""),
                    definitionHash=str(bundle.get("definitionHash") or ""), sourceHash=str((bundle.get("runtime") or {}).get("sourceHash") or ""),
                    activeIntervals=[dict(fromUs=a, toUs=b) for a, b in enabled[str(key)]],
                    coverageKnown=bool(enabled[str(key)]))
        by_id[str(key)] = item
        metadata.append(item)
    fill_by_order = defaultdict(list)
    seen_fills = defaultdict(dict)
    conflicting_fills = set()
    position_by_order = defaultdict(list)
    attempts = defaultdict(list)
    for fill_key, fill in snapshot["fills"].items():
        if str(fill.get("status", "")).upper() == "CONFIRMED":
            owner = str(fill.get("orderId"))
            identity = str(fill.get("id") or fill_key)
            if identity in seen_fills[owner]:
                if seen_fills[owner][identity] != fill:
                    conflicting_fills.add(owner)
                continue
            seen_fills[owner][identity] = fill
            fill_by_order[owner].append(fill)
    for position in snapshot["positions"].values():
        position_by_order[str(position.get("orderId") or position.get("id"))].append(position)
    for event in snapshot["events"]:
        details = event.get("details") or {}
        if event.get("type") == "ATTEMPT" and details.get("mode") == "live":
            pending = (details.get("account") or {}).get("pending") or {}
            attempts[str(details.get("instanceId"))].append((pending, (details.get("account") or {}).get("step")))
    legacy = defaultdict(list)
    for event in snapshot['events']:
        details = event.get('details') or {}
        if event.get('type') in LOCAL and details.get('orderId'):
            legacy[str(details['orderId'])].append(event)
    records = []
    for order_id, order in snapshot["orders"].items():
        iid = str(order.get("instanceId") or "")
        instance = by_id.get(iid, dict(instanceId=iid, strategyId="", strategyName="未知策略", sizing="", source="",
                         paperAccountId="", fingerprint="", definitionHash="", sourceHash="", createdUs=None,
                         activeIntervals=[], coverageKnown=False))
        evidence = order.get("comparisonEvidence") or {}
        m = market(order.get("market") or evidence.get("market"))
        candidates = [p for p in attempts[iid] if p[0].get("side") == order.get("side") and _same_market(m, market(p[0].get("market")))]
        pending, old_step = candidates[0] if len(candidates) == 1 else ({}, None)
        audit = dict(order['audit']) if 'audit' in order else project(order)
        blocks = legacy.get(str(order_id), ())
        if len(blocks) == 1 and order.get('status') == 'REJECTED':
            event = blocks[0]
            detail = event['details']
            if (detail.get('instanceId', iid) == iid and detail.get('side', order.get('side')) == order.get('side')
                    and (not detail.get('decisionId') or detail['decisionId'] == (order.get('decisionId') or evidence.get('decisionId')))
                    and audit.get('rejectStage', event['type']) == event['type']):
                event_type = detail.get('audit', {}).get('orderType')
                if event_type and not audit.get('typeConflict'):
                    if audit.get('orderType', event_type) != event_type:
                        audit.pop('orderType')
                        audit['typeConflict'] = True
                    else:
                        audit['orderType'] = event_type
                for key in ('localDepth', 'metadataReview', 'executionTiming'):
                    if key in detail.get('audit', {}):
                        audit.setdefault(key, detail['audit'][key])
                audit.update(rejectStage=event['type'], rejectedUs=stamp(event.get('atUs')))
                if proof := reason_evidence(detail.get('reasonEvidence')):
                    audit['reasonEvidence'] = proof
                if labels := event_reasons(detail):
                    audit.setdefault('rejectionReason', labels[0])
                    audit['_blockReasons'] = labels
        order_type = audit.get('orderType')
        record = dict(instance, market=m, side=str(order.get("side") or "").upper(), orderId=str(order_id),
            remoteId=order.get("remoteId"), budget=numeric(evidence.get("budget", order.get("budget"))),
            step=stamp(evidence.get("step", old_step)),
            initialCapital=numeric(evidence.get("initialCapital")),
            decisionUs=stamp(evidence.get("decisionUs", pending.get("decisionUs"))),
            executionUs=stamp(evidence.get("exchangeExecutionUs")),
            submittedUs=stamp(evidence.get("submittedUs")), acknowledgedUs=stamp(evidence.get("acknowledgedUs")),
            confirmedUs=stamp(evidence.get("confirmedUs")),
            decisionId=str(order.get("decisionId") or evidence.get("decisionId") or ""),
            quantity=None, vwap=None, fee=None, cost=None, pnl=None, status="unknown", **audit,
            fok=order_type == 'FOK' if order_type else None, _ambiguous=False)
        ctx = order.get('comparisonContext') or evidence.get('comparisonContext')
        if not ctx and record['decisionId'] and pending.get('decisionId') == record['decisionId']:
            ctx = pending.get('comparisonContext')
        if clean := context(ctx,m.get('startUs'),record['decisionUs']):
            record['comparisonContext'] = clean
            runtime = clean.get('runtime',{})
            for k in ('step','budget','initialCapital','amountMode','cap'):
                if record.get(k) is None and k in runtime:
                    record[k] = runtime[k]
        # Current instance allocation may have changed; never infer historical capital from current config.
        if record["initialCapital"] is None:
            record["_missingCapital"] = True
        raw_status = str(order.get("status") or "UNKNOWN").upper()
        record["status"] = {"FILLED": "filled", "PARTIAL_FILLED": "partial_filled", "CANCELED": "canceled",
                            "REJECTED": "rejected"}.get(raw_status, "unknown" if raw_status == "UNKNOWN" else "pending")
        fills = fill_by_order[str(order_id)]
        if fills:
            fields = [(number(f.get("quantity")), number(f.get("price")), number(f.get("principal")), number(f.get("fee"))) for f in fills]
            if all(all(v is not None and v >= 0 for v in group) for group in fields):
                quantity = sum((g[0] for g in fields), Decimal(0))
                principal = sum((g[2] for g in fields), Decimal(0))
                fee = sum((g[3] for g in fields), Decimal(0))
                record.update(quantity=str(quantity), vwap=str(principal / quantity) if quantity else None,
                              fee=str(fee), cost=str(principal + fee))
        positions = position_by_order[str(order_id)]
        if len(positions) > 1:
            record["_ambiguous"] = True
        elif len(positions) == 1:
            position = positions[0]
            record.update({k:position[k] for k in TIMES if valid(position.get(k))})
            if raw_status not in PENDING and position.get("status") == "RESOLVED":
                record["status"] = "settled"
                record["pnl"] = numeric(position.get("pnl"))
                # Positions can reconstruct ledger totals when older fills are absent; fee is still explicit.
                for name in ("quantity", "cost", "fee"):
                    if record[name] is None:
                        record[name] = numeric(position.get(name))
                q, c, f = number(record["quantity"]), number(record["cost"]), number(record["fee"])
                if record["vwap"] is None and q and c is not None and f is not None:
                    record["vwap"] = str((c - f) / q)
        if record["status"] == "canceled" and number(record.get("quantity")) and number(record["quantity"]) > 0:
            record["status"] = "partial_filled"
        record["rawStatus"] = raw_status
        if str(order_id) in conflicting_fills:
            record.update(_ambiguous=True, quantity=None, vwap=None, fee=None, cost=None, pnl=None)
        records.append(record)
    blocks = {(b['instanceId'], b['decisionId']): b for b in _rejections(snapshot)}
    for record in records:
        block = blocks.get((record['instanceId'], record.get('decisionId')))
        if record['rawStatus'] != 'REJECTED':
            continue
        stage, code = record.get('rejectStage'), record.get('rejectionCode')
        risk = block and block['side'] == record['side'] and _same_market(block['market'], record['market'])
        sent = any(record.get(k) is not None for k in ('submittedUs', 'transportCallStartedUs',
                   'transportReturnedUs', 'acknowledgedUs', 'confirmedUs', 'executionUs'))
        if (record['_ambiguous'] or record.get('quantity') or (stage or risk) and (code or sent or record.get('remoteId'))
                or code == 'fok_not_filled' and (record.get('typeConflict') or record.get('fok') is False)):
            record['rejectOrigin'] = 'conflict'
        elif stage in LOCAL:
            record['rejectOrigin'] = 'local'
            record['blocking'] = dict(stage=LOCAL[stage], rejectStage=stage, atUs=record.get('rejectedUs'),
                                      reasons=record.get('_blockReasons', []),
                                      reasonEvidence=record.get('reasonEvidence', {}),
                                      reason=record.get('rejectionReason') or '未记录可公开原因')
        elif risk:
            record.update(blocking=block, rejectOrigin='local')
        elif code in VENUE:
            record['rejectOrigin'] = 'venue'
        else:
            record['rejectOrigin'] = 'unknown'
    return records, metadata


def _base(record):
    return tuple(record.get(k) for k in ("source", "paperAccountId", "fingerprint", "strategyId", "sizing", "side"))


def _rejections(snapshot):
    attempts, rejected = defaultdict(list), defaultdict(list)
    for event in snapshot["events"]:
        details = event.get("details") or {}
        instance_id, decision_id = details.get("instanceId"), details.get("decisionId")
        if not instance_id or not decision_id:
            continue
        key = (str(instance_id), str(decision_id))
        if event.get("type") == "ATTEMPT" and details.get("mode") == "live":
            pending = (details.get("account") or {}).get("pending") or {}
            nested_id = pending.get("decisionId") or (pending.get("comparisonEvidence") or {}).get("decisionId")
            if nested_id and nested_id != decision_id:
                continue
            attempts[key].append(pending)
        elif event.get("type") == "RISK_REJECTED" and details.get('mode', 'live') == 'live':
            rejected[key].append(dict(details, atUs=event.get('atUs')))
    result = []
    for key, values in rejected.items():
        if len(values) != 1 or len(attempts[key]) != 1:
            continue
        rejection, attempt = values[0], attempts[key][0]
        m, side = market(attempt.get("market")), attempt.get("side")
        if side not in {"UP", "DOWN"} or not (m.get("slug") or m.get("conditionId")):
            continue
        if rejection.get("side") and rejection["side"] != side:
            continue
        if rejection.get("market") and not _same_market(m, market(rejection["market"])):
            continue
        raw_stage = next((rejection.get(name) for name in
                          ('rejectStage', 'blockingStage', 'stage', 'phase', 'rejectionStage') if rejection.get(name)), '')
        stage = LOCAL.get(str(raw_stage), {'pre_sign': 'pre_sign', 'prepare': 'prepare', 'pre_send': 'pre_send',
                                           'preflight': 'pre_send'}.get(str(raw_stage), 'risk'))
        reasons = event_reasons(rejection)
        reason = reasons[0] if reasons else '未记录可公开原因'
        result.append(dict(instanceId=key[0], decisionId=key[1], market=m, side=side, rejectStage='RISK_REJECTED',
                           reasons=reasons, reason=reason, stage=stage,
                           **{k:rejection[k] for k in ('reasonEvidence','riskStatus') if k in rejection},
                           **{k:attempt[k] for k in ('comparisonContext','decisionUs') if k in attempt},
                           atUs=rejection.get('atUs')))
    return result


def _in_window(record, instance):
    at = record.get("decisionUs")
    return at is not None and any(at >= w["fromUs"] and (w["toUs"] is None or at < w["toUs"])
                                  for w in instance.get("activeIntervals", []))


def _public_record(record):
    if record is None:
        return None
    extra = (*TIMES, "move1", "move3", "move5", "rejectStage", "rejectionCode", "rejectOrigin", "rejectionReason", "rejectedUs", "typeConflict",
            "localDepth", "sendLiquidity", "rejectionDepth", "decisionBook", "submissionBook", "entryMotion",
            "executionTiming", "metadataReview", "transportCallStartedUs", "transportReturnedUs", "dueUs", "amountMode", "cap",
            "contentHash", "sourceHash", "configHash", "comparisonContext", "reasonEvidence", "decisionTrace",
            "bookSummary", "riskReasons", "wouldSend", "blockReason")
    keys = ("status", "orderId", "remoteId", "decisionUs", "executionUs", "submittedUs", "acknowledgedUs", "confirmedUs", "rawStatus", "orderType", "fok", "budget", "step", "initialCapital", "quantity", "vwap", "fee", "cost", "pnl")
    return dict(recordId=_id(record.get("source"), record.get("paperAccountId"), record.get("fingerprint"),
                           record.get("instanceId"), record.get("orderId"), record["market"], record["side"]),
                **{key: record.get(key) for key in keys}, **{key: record[key] for key in extra if key in record})


def _row(paper, live, *, status=None, instances=None, blocking=None):
    origin = live or paper
    missing, reasons, notes = [], [], []
    comparable = settled = account_ok = False
    capital_mismatch = False
    confidence = "unmatched"
    if paper and live:
        confidence = "decision_id" if paper["decisionId"] and paper["decisionId"] == live["decisionId"] else "candidate"
        for field in ("budget", "step"):
            if paper.get(field) is None or live.get(field) is None:
                missing.append(field)
            elif number(paper[field]) != number(live[field]):
                reasons.append(f"{field}不同")
        capital_mismatch = paper.get("initialCapital") is not None and live.get("initialCapital") is not None and \
            number(paper["initialCapital"]) != number(live["initialCapital"])
        for field in ("definitionHash", "sourceHash"):
            if paper.get(field) and live.get(field) and paper[field] != live[field]:
                reasons.append(f"{field}不同")
        capital_known = paper.get("initialCapital") is not None and live.get("initialCapital") is not None
        capital_same = capital_known and number(paper["initialCapital"]) == number(live["initialCapital"])
        if not capital_known:
            notes.append("初始分配本金证据缺失；同预算同档位的记录差仍可观察，无法证明账户环境一致")
        elif not capital_same:
            notes.append("两侧初始分配本金不同，单独标注账户环境；不把本金差归为执行误差")
        intent_ok = not missing and not reasons
        account_ok = intent_ok and capital_same
        if confidence == "candidate":
            notes.append("独立运行记录的候选配对；差异包含信号时机和行情差异，不能解释为纯执行误差")
        if paper["status"] in {"filled", "settled"} or live["status"] in {"filled", "partial_filled", "settled"}:
            for name in ("quantity", "vwap", "fee", "cost"):
                if paper.get(name) is None or live.get(name) is None:
                    missing.append(name)
        if not paper.get("_filled") and paper["status"] == "settled":
            missing.append("paperFill")
        if paper.get("decisionUs") is None or live.get("decisionUs") is None:
            missing.append("decisionUs")
        if paper["decisionId"] and live["decisionId"] and paper["decisionId"] != live["decisionId"]:
            notes.append("两侧决策ID不同，仅按策略来源和本场方向候选配对")
        pending = paper["status"] in {"pending", "filled", "unknown"} or live["status"] in {"pending", "filled", "partial_filled", "unknown"}
        comparable = intent_ok and not missing
        settled = comparable and paper["status"] == live["status"] == "settled" and paper.get("pnl") is not None and live.get("pnl") is not None
        status = status or ("account_mismatch" if reasons else "pending" if pending else "insufficient_evidence" if missing else "matched")
        if live.get("rawStatus") == "PARTIAL_FILLED":
            notes.append("实盘为已终结的部分成交，按实际已确认份额比较")
        if live.get("executionUs") is None:
            notes.append("缺少交易所成交时间；本机确认时间不等同于真实成交时间")
    else:
        status = status or ("live_only" if live else "paper_only")
        if (live or paper).get("status") in {"pending", "unknown", "filled", "partial_filled"}:
            notes.append("尚未最终确认或结算，未计入亏损和配对收益")
            status = status if status == "ambiguous" else "pending"
    detail_codes = []
    reason_set = set(reasons)
    if "budget不同" in reason_set:
        detail_codes.append("budget_mismatch")
    if "step不同" in reason_set:
        detail_codes.append("step_mismatch")
    if capital_mismatch:
        detail_codes.append("initial_capital_mismatch")
    if any(value in reason_set for value in ("definitionHash不同", "sourceHash不同")):
        detail_codes.append("strategy_hash_mismatch")
    if blocking:
        detail_codes.append({'pre_sign': 'live_pre_sign_blocked', 'prepare': 'live_prepare_blocked',
                             'pre_send': 'live_pre_send_blocked'}.get(blocking.get('stage'), 'live_risk_blocked'))
        reasons.append(f"{DETAIL_LABELS[detail_codes[-1]]}：{blocking.get('reason') or '未记录原因'}")
    live_raw = str((live or {}).get("rawStatus") or "").upper()
    if live_raw == "UNKNOWN":
        detail_codes.append("live_unknown")
    elif live and not blocking and status != 'ambiguous' and live_raw in ('REJECTED', 'CANCELED', 'CANCELLED'):
        venue = live.get('rejectOrigin') == 'venue'
        if (not live.get('quantity') and not live.get('typeConflict') and live.get('fok') is not False and
                ((venue and live.get('rejectionCode') == 'fok_not_filled') or
                 (live_raw in ('CANCELED', 'CANCELLED') and live.get('fok') and live.get('remoteId')))):
            detail_codes.append('live_fok_zero_fill')
            reasons.append('平台FOK订单未产生已确认成交')
        elif live_raw == 'REJECTED':
            detail_codes.append('live_venue_rejected' if venue else 'live_reject_unknown')
            reasons.append(live.get('rejectionReason') if venue else '拒绝阶段缺失或证据冲突，不判为平台 FOK 零成交')
    if not paper and live:
        detail_codes.append("live_only")
    elif paper and not live and not blocking:
        detail_codes.append("paper_only")
    detail_codes = list(dict.fromkeys(detail_codes))
    primary_detail = next((code for code in detail_codes if code in DETAIL_LABELS), None)
    if status == "ambiguous":
        confidence, comparable, settled, account_ok = "ambiguous", False, False, False
        reasons.append("重复或冲突证据不能唯一配对")
    delta = {key: None for key in ("vwap", "quantity", "fee", "cost", "pnl", "decisionMs", "executionMs")}
    if paper and live and comparable:
        for key in ("vwap", "quantity", "fee", "cost"):
            a, b = number(paper.get(key)), number(live.get(key))
            if a is not None and b is not None:
                delta[key] = str(b - a)
        for field, output in (("decisionUs", "decisionMs"), ("executionUs", "executionMs")):
            if paper.get(field) is not None and live.get(field) is not None:
                delta[output] = (live[field] - paper[field]) / 1000
        if settled:
            delta["pnl"] = str(number(live["pnl"]) - number(paper["pnl"]))
    return dict(id=_id(origin.get("instanceId"), origin.get("paperAccountId"), origin["market"], origin["side"], origin.get("orderId"), status),
        status=status, statusLabel=LABELS[status], statusDetail=primary_detail, statusDetailLabel=DETAIL_LABELS.get(primary_detail),
        instanceId=live.get("instanceId", "") if live else "",
        instanceIds=instances or ([live["instanceId"]] if live else []), strategyId=origin.get("strategyId", ""),
        strategyName=origin.get("strategyName", origin.get("strategyId", "")), sizing=origin.get("sizing", ""),
        source=origin.get("source", ""), paperAccountId=origin.get("paperAccountId", ""),
        **origin["market"], side=origin["side"], paper=_public_record(paper), live=_public_record(live), delta=delta,
        blocking=blocking, match=dict(confidence=confidence, executionComparable=comparable, settledComparable=settled,
                   accountComparable=account_ok, missing=sorted(set(missing)), reasons=reasons,
                   classifications=detail_codes, blockingStage=blocking.get("stage") if blocking else None,
                   blockingReason=blocking.get("reason") if blocking else None), notes=notes)


def _separate_unsent(first, later, orders):
    """Only a proven local veto can step aside for a subsequent T121 order.

    The export does not prove that the recheck option was enabled. Keep two
    distinct records and never infer a causal link, retry or platform receipt.
    """
    if (first['source'] != 't121-v1' or first['instanceId'] != later['instanceId']
            or first['_ambiguous'] or later['_ambiguous'] or not _same_market(first['market'], later['market'])
            or first.get('rejectOrigin') != 'local' or first.get('rejectStage') not in ('SIGN_GATE_REJECTED', 'SEND_GATE_REJECTED')
            or later.get('rejectOrigin') in ('local', 'conflict') or later.get('rejectStage') in LOCAL):
        return False
    if not (later.get('submittedUs') or later.get('transportCallStartedUs') or later.get('acknowledgedUs')
            or later.get('rejectOrigin') == 'venue' or later['status'] in ('filled', 'partial_filled', 'settled')):
        return False
    a, b = [orders[r['orderId']] for r in (first, later)]
    ea, eb = a.get('comparisonEvidence') or {}, b.get('comparisonEvidence') or {}
    da, db = a.get('decisionId') or ea.get('decisionId'), b.get('decisionId') or eb.get('decisionId')
    at, then = stamp(ea.get('decisionUs')), stamp(eb.get('decisionUs'))
    if not at or not then or at >= then or (da and da == db):
        return False
    if first.get('rejectedUs') and not at <= first['rejectedUs'] <= then:
        return False
    return all(x is None or y is None or x == y for x, y in (
        (ea.get('configHash'), eb.get('configHash')), (first['step'], later['step']),
        (number(first['budget']), number(later['budget']))))


def compare(snapshot, paper_sources, *, intervals=None, coverage=None):
    papers = paper_records(paper_sources)
    lives, instances = live_records(snapshot)
    if coverage is not None:
        # Imported intervals are disjoint, sorted and half-open. Even if the
        # market slug matches, two partial files cannot bridge an uncovered gap.
        from bisect import bisect_right
        starts = [span['fromUs'] for span in coverage]

        def segment(at):
            if at is None:
                return None
            index = bisect_right(starts, at) - 1
            return index if index >= 0 and at < coverage[index]['toUs'] else None

        papers = [p for p in papers if segment(p.get('decisionUs')) is not None]
        for live in lives:
            # Imported IDs are device aliases, not shared decision IDs. Local
            # risk event correlation already ran inside live_records().
            live['decisionId'] = ''
            if not snapshot['orders'][live['orderId']]['comparisonEvidence'].get('decisionUs'):
                # The local legacy attempt fallback is not an authoritative
                # decision time for an imported order from a partial file.
                live['decisionUs'] = None
    if intervals is not None:
        # An offline package proves activation only within its own covered slices.
        for inst in instances:
            enabled = intervals.get(inst['instanceId'], [])
            inst.update(activeIntervals=enabled, coverageKnown=bool(enabled))
    rejected = _rejections(snapshot)
    index = defaultdict(set)
    for i, paper in enumerate(papers):
        for name in ("slug", "conditionId"):
            if paper["market"].get(name):
                index[(_base(paper), name, paper["market"][name])].add(i)
    edges = defaultdict(list)
    reverse = defaultdict(list)
    for j, live in enumerate(lives):
        candidates = set()
        for name in ("slug", "conditionId"):
            if live["market"].get(name):
                candidates.update(index.get((_base(live), name, live["market"][name]), ()))
        for i in candidates:
            paper = papers[i]
            if coverage is not None and segment(live.get('decisionUs')) != segment(paper['decisionUs']):
                continue
            if _same_market(paper["market"], live["market"]) and (live.get("createdUs") is None or paper.get("decisionUs") is None or paper["decisionUs"] >= live["createdUs"]):
                edges[j].append(i)
                reverse[i].append(j)
    prior = {}
    for i, candidates in reverse.items():
        if papers[i]['source'] != 't121-v1' or papers[i]['_ambiguous'] or len(candidates) != 2:
            continue
        a, b = sorted(candidates, key=lambda j: lives[j].get('decisionUs') or 0)
        if (len(edges[a]) == len(edges[b]) == 1 and _separate_unsent(lives[a], lives[b], snapshot['orders'])
                and not (papers[i]['decisionId'] and papers[i]['decisionId'] == lives[a]['decisionId'])):
            edges[a] = []
            reverse[i] = [b]
            prior[b] = dict(lives[a]['blocking'], decisionUs=lives[a]['decisionUs'])
    rows, consumed = [], set()
    for j, live in enumerate(lives):
        candidates = edges[j]
        if len(candidates) == 1 and len(reverse[candidates[0]]) == 1:
            i = candidates[0]
            paper = papers[i]
            ambiguous = live["_ambiguous"] or paper["_ambiguous"]
            rows.append(_row(paper, live, status="ambiguous" if ambiguous else None,
                             blocking=live.get("blocking")))
            if j in prior:
                rows[-1]['priorLocalBlock'] = prior[j]
                rows[-1]['notes'].append('同场此前另有本地拦截，未发送。此条为后续独立决策，不据此认定启用了复判。')
            consumed.add(i)
        else:
            rows.append(_row(None, live, status="ambiguous" if candidates or live["_ambiguous"] else None,
                             blocking=live.get("blocking")))
    # Show paper-only opportunities only while the matching live instance was actually enabled.
    # An exported bundle or observe-only activation alone is not evidence of a missed live trade.
    for i, paper in enumerate(papers):
        if i in consumed:
            continue
        related = [inst for inst in instances if _base({**inst, "side": paper["side"]}) == _base(paper) and _in_window(paper, inst)]
        if reverse[i]:
            related_ids = list(dict.fromkeys(lives[j]["instanceId"] for j in reverse[i]))
            rows.append(_row(paper, None, status="ambiguous", instances=related_ids))
        elif related:
            row = _row(paper, None, status="ambiguous" if paper["_ambiguous"] or len(related) > 1 else None,
                       instances=[inst["instanceId"] for inst in related])
            candidates = [item for item in rejected if item["instanceId"] in row["instanceIds"] and
                          (coverage is None or segment(item.get('atUs')) == segment(paper['decisionUs'])) and
                          item["side"] == paper["side"] and _same_market(item["market"], paper["market"])]
            if len(candidates) == 1 and not paper["_ambiguous"]:
                row = _row(paper, None, status="ambiguous" if paper["_ambiguous"] or len(related) > 1 else None,
                           instances=[inst["instanceId"] for inst in related], blocking=candidates[0])
                row["notes"].append("实盘同场同方向决策被风控拒绝（拒绝事件已与唯一实盘决策ID关联）：" + "；".join(candidates[0]["reasons"]))
                row["notes"].append("拒单原因属于同场诊断证据，不证明两侧使用了同次决策或相同行情输入")
            rows.append(row)
    rows.sort(key=lambda row: ((row.get("paper") or row.get("live") or {}).get("decisionUs") or row.get("startUs") or 0), reverse=True)
    return rows, instances

"""Append-only paper cohorts sharing the existing feed and feature snapshot.

A new cohort never changes inventory-v1's registry, directory or fingerprint.
Only signal types supported by the live feature engine can be registered here.
"""
from __future__ import annotations

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from time import perf_counter
from ..state_views import BATCH_METADATA
import hashlib
import json
import math
from pathlib import Path
import re
import threading

from ...execution import principal_fok, venue_fok
from .governance import EXECUTION_MODEL
from .inventory import InventoryEngine, REGISTRY


IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
ALLOWED_PARAMETERS = {
    "minRemaining", "maxRemaining", "askMin", "strictCap", "lagMs", "timeframe",
    "period", "factor", "emaMinutes", "gapReset", "threshold", "horizon", "reverse",
}
TRENDS = {(tf, 14, factor) for tf in (1, 5, 15) for factor in (1.5, 2., 3.)} | {(1, 10, 3.)}


def identifier(value, field):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError(f"{field}只允许1至64位字母、数字、下划线和短横线")
    return value


def load_definitions(path: Path | None) -> list[dict]:
    if path is None or not path.exists():
        return []
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict) or set(payload) != {"schemaVersion", "batches"} or payload["schemaVersion"] != 1:
        raise ValueError("纸上批次配置需要schemaVersion=1和batches")
    if not isinstance(payload["batches"], list) or len(payload["batches"]) > 32:
        raise ValueError("纸上批次需要列表，最多32批")
    templates = {spec["id"]: spec for spec in REGISTRY["strategies"]}
    result, seen = [], set()
    for batch in payload["batches"]:
        if not isinstance(batch, dict) or set(batch) - {"id", "label", "enabled", "definitionVersion", "strategies", "catalog", "executionDelaysMs", "executionProfile", "retryPolicy", "bookPolicy"}:
            raise ValueError("纸上批次含未知字段")
        key = identifier(batch.get("id"), "批次ID")
        if key in seen or key in {"existing-inventory", "existing-legacy", "inventory", "legacy"}:
            raise ValueError("纸上批次ID重复或占用旧账本身份")
        seen.add(key)
        if type(batch.get("enabled", False)) is not bool:
            raise ValueError("enabled必须为布尔值")
        if not batch.get("enabled", False):
            continue
        version = identifier(batch.get("definitionVersion"), "规则版本")
        label = batch.get("label", key)
        if not isinstance(label, str) or not 1 <= len(label) <= 120:
            raise ValueError("批次名称需要1至120个字符")
        profile = batch.get('executionProfile')
        if 'bookPolicy' in batch:
            from ..paper_rest import POLICY
            if (profile != venue_fok.PROFILE or batch['bookPolicy'] != POLICY or version != POLICY or batch.get('catalog') != REGISTRY['version']
                    or key != 'rest-fok-inventory-v1' or batch.get('retryPolicy') is not None):
                raise ValueError('REST备用只支持独立的原81首次FOK对照')
        if batch.get('catalog') in ('t121-v1', 't123-v1') or key == 't123-v1':
            if key != batch.get('catalog') or version != key or set(batch)-{'id','label','enabled','definitionVersion','catalog'}:
                raise ValueError('策略族仅支持冻结的独立批次')
            result.append(dict(batchId=key,label=label,catalog=key,definitionVersion=version))
            continue
        if profile not in (None, venue_fok.PROFILE, principal_fok.PROFILE):
            raise ValueError('未知纸上成交条件版本')
        if profile == principal_fok.PROFILE and (version != profile or
                batch.get('catalog') not in (REGISTRY['version'], 'new-methods-v1') or
                batch.get('executionDelaysMs', [300]) != [300] or
                (batch.get('catalog') == 'new-methods-v1' and 'executionDelaysMs' not in batch)):
            raise ValueError('本金FOK须使用独立版本、冻结原81或新63目录及300毫秒延迟')
        retry = batch.get('retryPolicy')
        if retry is not None:
            from .retry_policy import identity
            identity(retry)
            if not profile or batch.get('executionDelaysMs', [300]) != [300]:
                raise ValueError('重试观察须使用独立FOK批次及300毫秒延迟')
        if batch.get('catalog') == REGISTRY['version']:
            if not profile or 'strategies' in batch or 'executionDelaysMs' in batch:
                raise ValueError('原候选全集只支持独立V2成交对照批次')
            definition = dict(batchId=key, label=label, definitionVersion=version,
                executionProfile=profile, executionDelayMs=300, executionModelVersion=f'{profile}-delay300',
                strategies=deepcopy(REGISTRY['strategies']))
            if batch.get('bookPolicy'):
                definition['bookPolicy'] = batch['bookPolicy']
            if retry:
                definition['retryPolicy'] = retry
            result.append(definition)
            continue
        if batch.get("catalog") is not None:
            from .new_methods_registry import REGISTRY as NEW_REGISTRY
            from .new_methods_engine import execution_model_version
            if batch["catalog"] != NEW_REGISTRY["version"] or "strategies" in batch:
                raise ValueError("未知新方法目录或混用了模板定义")
            delays = batch.get("executionDelaysMs", [300, 1000])
            if not isinstance(delays, list) or not delays or any(type(d) is not int or d not in (300, 1000) for d in delays) or len(set(delays)) != len(delays):
                raise ValueError("执行观察仅支持不重复的300毫秒和1秒")
            for delay in delays:
                variant = identifier(f"{key}-d{delay}", "执行观察批次ID")
                if variant in seen:
                    raise ValueError("执行观察批次ID重复")
                seen.add(variant)
                specs = deepcopy(NEW_REGISTRY["strategies"])
                for spec in specs:
                    spec["executionDelayMs"] = delay
                definition = dict(batchId=variant, executionGroupId=key, label=label,
                                   definitionVersion=version, executionDelayMs=delay,
                                   catalog=NEW_REGISTRY["version"],
                                   executionModelVersion=execution_model_version(delay), strategies=specs)
                if profile:
                    definition.update(executionProfile=profile, executionModelVersion=f'{profile}-delay{delay}')
                if retry:
                    definition['retryPolicy'] = retry
                result.append(definition)
            continue
        if "executionDelaysMs" in batch:
            raise ValueError("原模板批次不可静默改变执行延迟")
        rows = batch.get("strategies")
        if not isinstance(rows, list) or not 1 <= len(rows) <= 250:
            raise ValueError("每批需要1至250条策略")
        specs, ids = [], set()
        for item in rows:
            if not isinstance(item, dict) or set(item) - {"baseStrategyId", "id", "name", "parameters"}:
                raise ValueError("策略定义含未知字段")
            base = templates.get(item.get("baseStrategyId"))
            if base is None:
                raise ValueError("未知实时策略模板；新信号需要先实现实时适配器")
            spec = deepcopy(base)
            spec["id"] = identifier(item.get("id"), "策略ID")
            if spec["id"] in ids:
                raise ValueError("同批策略ID重复")
            ids.add(spec["id"])
            name = item.get("name", spec["id"])
            if not isinstance(name, str) or not 1 <= len(name) <= 160:
                raise ValueError("策略名称需要1至160个字符")
            parameters = item.get("parameters", {})
            if not isinstance(parameters, dict) or set(parameters) - ALLOWED_PARAMETERS:
                raise ValueError("存在尚未支持的实时参数")
            mode = spec["mode"]
            if mode != "window" and set(parameters) & {"threshold", "reverse"}:
                raise ValueError("连续局数和反买参数仅适用于连续局数模板")
            if mode not in {"window", "engulfing"} and "horizon" in parameters:
                raise ValueError("跟随窗口仅适用于连续局数或吞没模板")
            if mode in {"window", "engulfing"} and set(parameters) & {"timeframe", "period", "factor", "emaMinutes"}:
                raise ValueError("该模板不使用ATR或EMA参数，不能设置无效过滤")
            spec.update(parameters)
            spec.update(name=name, baseStrategyId=item["baseStrategyId"], historical=None,
                        classification="prospective_new_batch")
            _validate_parameters(spec)
            specs.append(spec)
        definition = dict(batchId=key, label=label, definitionVersion=version,
                          executionModelVersion=EXECUTION_MODEL, strategies=specs)
        if profile:
            definition.update(executionProfile=profile, executionDelayMs=300,
                              executionModelVersion=f'{profile}-delay300')
        if retry:
            definition['retryPolicy'] = retry
        result.append(definition)
    return result


def _validate_parameters(spec):
    for name in ("minRemaining", "maxRemaining", "lagMs", "timeframe", "period"):
        if type(spec[name]) is not int:
            raise ValueError(f"{name}需要整数")
    if not 0 <= spec["minRemaining"] <= spec["maxRemaining"] <= 300 or not 0 <= spec["lagMs"] <= 60_000:
        raise ValueError("剩余时间或收盘延迟超出支持范围")
    for name in ("strictCap", "gapReset"):
        if type(spec[name]) is not bool:
            raise ValueError(f"{name}需要布尔值")
    if isinstance(spec["askMin"], bool) or not isinstance(spec["askMin"], (float, int)) or not math.isfinite(spec["askMin"]) or not 0 <= spec["askMin"] <= .5:
        raise ValueError("卖一价格下限必须在0至0.50")
    if isinstance(spec["factor"], bool) or not isinstance(spec["factor"], (float, int)):
        raise ValueError("ATR系数需要数值")
    if (spec["timeframe"], spec["period"], spec["factor"]) not in TRENDS:
        raise ValueError("该周期/ATR参数尚无共享实时指标，不允许静默使用其他指标")
    if spec.get("emaMinutes") not in (None, 15, 60):
        raise ValueError("EMA过滤只支持15或60分钟")
    if spec["mode"] == "window":
        if type(spec.get("threshold")) is not int or not 1 <= spec["threshold"] <= 20:
            raise ValueError("连续局数需要1至20的整数")
        horizon = spec.get("horizon")
        if (horizon is not None and (type(horizon) is not int or not 0 <= horizon <= 20)) or type(spec.get("reverse")) is not bool:
            raise ValueError("跟随窗口和反买参数无效")
    elif spec["mode"] == "engulfing" and (type(spec.get("horizon")) is not int or not 1 <= spec["horizon"] <= 20):
        raise ValueError("吞没跟随窗口需要1至20的整数")


class PaperBatchManager:
    def __init__(self, directory: Path, config_path: Path | None, started_us: int):
        self.engines, self.errors, self.definitions = {}, {}, []
        self.candle = None
        self.clock = None
        self._writes = ThreadPoolExecutor(max_workers=3, thread_name_prefix='paper-journal')
        self._tick_lock = threading.Lock()
        self.last_timing = {}
        self.directory, self.config_path = directory, config_path
        self.feature_lock = threading.RLock()
        self.features, self.feature_snapshot, self.feature_grid = None, {}, None
        from .retry_policy import SignalCache
        self.retry_signals = SignalCache()
        try:
            definitions = load_definitions(config_path)
            self.definitions = [d for d in definitions if d.get('catalog') not in ('t121-v1','t123-v1')]
            # Keep large grouped accounts outside the generic rankings, snapshots
            # and quadratic pairing pipeline. They have their own indexed view.
            for definition in definitions:
                if definition.get('catalog') != 't123-v1':
                    continue
                try:
                    from .clock_engine import ClockEngine
                    path = directory/'t123-v1'
                    if path.is_symlink():
                        raise ValueError('T123 目录不能是符号链接')
                    path.mkdir(parents=True,exist_ok=True)
                    self._manifest(path, definition, started_us)
                    self.clock = ClockEngine(path, started_us)
                except Exception as exc:
                    self.errors['t123-v1'] = f'{type(exc).__name__}: {exc}'
            if any(d.get('catalog') == 't121-v1' for d in definitions):
                try:
                    from .candle_engine import CandleEngine
                    path = directory/'t121-v1'
                    if path.is_symlink():
                        raise ValueError('T121 目录不能是符号链接')
                    path.mkdir(parents=True,exist_ok=True)
                    self._manifest(path,next(d for d in definitions if d.get('catalog')=='t121-v1'),started_us)
                    self.candle = CandleEngine(path,started_us)
                except Exception as exc:
                    self.errors['t121-v1'] = f'{type(exc).__name__}: {exc}'
        except (OSError, ValueError, TypeError, KeyError) as exc:
            self.errors["configuration"] = f"{type(exc).__name__}: {exc}"
        for definition in self.definitions:
            key = definition["batchId"]
            try:
                path = directory / key
                if path.is_symlink():
                    raise ValueError("批次目录不能是符号链接")
                path.mkdir(parents=True, exist_ok=True)
                self._manifest(path, definition, started_us)
                engine_class, extra = InventoryEngine, {}
                if definition.get("catalog") == "new-methods-v1":
                    from .new_methods_engine import NewMethodEngine
                    from .new_methods import NewMethodFeatures
                    engine_class = NewMethodEngine
                    if self.features is None:
                        self.features = NewMethodFeatures()
                    extra = dict(execution_delay_ms=definition["executionDelayMs"],
                                 execution_group_id=definition["executionGroupId"])
                if definition.get('executionProfile'):
                    extra['execution_profile'] = definition['executionProfile']
                    from .venue_engine import VenueInventoryEngine, VenueNewMethodEngine
                    engine_class = VenueNewMethodEngine if definition.get('catalog') == 'new-methods-v1' else VenueInventoryEngine
                    extra['execution_delay_ms'] = definition['executionDelayMs']
                    if definition.get('bookPolicy'):
                        extra['book_policy'] = definition['bookPolicy']
                if definition.get('retryPolicy'):
                    from .retry_engine import RetryInventoryEngine, RetryNewMethodEngine
                    engine_class = RetryNewMethodEngine if definition.get('catalog') == 'new-methods-v1' else RetryInventoryEngine
                    extra.update(retry_policy=definition['retryPolicy'], signal_cache=self.retry_signals)
                self.engines[key] = engine_class(
                    path, started_us, definition["strategies"], stop_after_failure=True,
                    batch_id=key, batch_label=definition["label"],
                    definition_version=definition["definitionVersion"],
                    account_namespace=f"paper-batch-v1:{key}", record_observations=False, **extra)
            except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
                self.errors[key] = f"{type(exc).__name__}: {exc}"

    @staticmethod
    def _manifest(directory, definition, started_us):
        canonical = json.dumps(definition, sort_keys=True, ensure_ascii=False, allow_nan=False)
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        path = directory / "manifest.json"
        if path.exists():
            old = json.loads(path.read_text(encoding="utf-8"))
            if old.get("definitionSha256") != digest:
                raise ValueError("该批次已启用，规则不可覆盖；请创建新批次ID")
        else:
            if (directory / "accounts.ndjson").exists():
                raise ValueError("批次账本缺少来源清单，禁止猜测规则或重置账户")
            with path.open("x", encoding="utf-8") as target:
                json.dump(dict(schemaVersion=1, enabledAtUs=started_us,
                               definitionSha256=digest, definition=definition,
                               sharedObservations="../../inventory-v1/observations"), target,
                          ensure_ascii=False, indent=2, allow_nan=False)

    def accept_bar(self, bar, received_us):
        if self.clock:
            self.clock.candles.accept(bar, received_us)
        if self.candle and 't121-v1' not in self.errors:
            try:
                self.candle.candles.accept(bar,received_us)
            except Exception as exc:
                self.errors['t121-v1'] = f'{type(exc).__name__}: {exc}'
        if self.features is not None:
            with self.feature_lock:
                self.features.accept_bar(bar, received_us)

    def accept_trade(self, event):
        if self.features is not None:
            with self.feature_lock:
                self.features.accept_trade(event)

    def tick(self, market, books, feed, data, labels, now, full_books=None, *, reserve_books=None):
        # Keep the signal cache and diagnostic callbacks serial. Only overlap
        # independent disk writes. No outstanding order/tick queue: every
        # journal must finish before the next capture or close.
        with self._tick_lock, ExitStack() as stack:
            self._tick(market, books, feed, data, labels, now, full_books, reserve_books, stack)

    def _tick(self, market, books, feed, data, labels, now, full_books, reserve_books, stack):
        timing, updates, submitted = {}, {}, set()
        if self.clock and 't123-v1' not in self.errors:
            try:
                self.clock.tick(market, books, feed, labels, now)
            except Exception as exc:
                self.errors['t123-v1'] = f'{type(exc).__name__}: {exc}'
        started = perf_counter()
        if self.candle and 't121-v1' not in self.errors:
            try:
                self.candle.tick(market,books,feed,labels,now)
            except Exception as exc:
                self.errors['t121-v1'] = f'{type(exc).__name__}: {exc}'
        timing['t121-v1'] = perf_counter()-started
        started = perf_counter()
        if self.features is not None:
            try:
                with self.feature_lock:
                    spot = feed.get("spot")
                    if spot:
                        self.features.accept_spot(spot["price"], spot.get("sourceUs", 0), spot.get("receivedUs", 0))
                    if market:
                        self.features.accept_books(market, full_books if full_books is not None else books, now)
                    grid = now // 1_000_000
                    if grid != self.feature_grid:
                        self.feature_snapshot = self.features.snapshot(now)
                        self.feature_grid = grid
            except Exception as exc:
                # Feature errors affect the new family only. Original workers
                # and template cohorts keep their own data and accounting.
                self.errors["new-method-features"] = f"{type(exc).__name__}: {exc}"
        timing['features'] = perf_counter()-started

        def finish(engine, future, start):
            key = engine.batch_id
            try:
                future.result()
                engine.coverage['lastTickMs'] = (perf_counter()-start)*1000
                engine.public_state = dict(engine.state(), **updates[key])
            except Exception as exc:
                self.errors[key] = engine.failure = f'{type(exc).__name__}: {exc}'
                engine.public_state = dict(engine.public_state, failure=engine.failure)

        def submit(engine, start):
            # Retain this engine's RLock on the tick thread until its immutable
            # event batch is durable. No other thread can tick/close it.
            stack.enter_context(engine.lock)
            submitted.add(engine.batch_id)
            stack.callback(finish, engine, self._writes.submit(engine._flush), start)

        def report():
            key = max(timing, key=timing.get)
            self.last_timing = dict(slowestBatch=key, slowestBatchMs=round(timing[key]*1000, 2),
                journalWaitMs=round((perf_counter()-wait_started)*1000, 2))

        stack.callback(report)
        wait_started = perf_counter()
        for key, engine in self.engines.items():
            if key not in self.errors:
                started = perf_counter()
                updates[key] = {}
                engine.defer_flush = submit
                try:
                    if getattr(engine, "execution_group_id", None):
                        if "new-method-features" in self.errors:
                            message = self.errors["new-method-features"]
                            with engine.lock:
                                for account in engine.accounts.values():
                                    if account['pending']:
                                        engine._no_fill(account, now, '特征模块异常，取消待执行模拟订单')
                            engine.tick(market, full_books if full_books is not None else books,
                                        feed, dict(featureError=message), labels, now)
                            updates[key]['runtimeError'] = message
                            continue
                        engine.tick(market, full_books if full_books is not None else books,
                                    feed, self.feature_snapshot, labels, now)
                        snapshot = self.feature_snapshot
                        coverage = dict(minuteBars=len(snapshot.get("minutes", [])),
                                        fiveMinuteBars=len(snapshot.get("five", [])),
                                        sigmaReady=any(r.get("sigma60") for r in snapshot.get("sigma", [])),
                                        spotSamples=len(snapshot.get("spots", [])),
                                        tradeSamples=len(snapshot.get("trades", [])),
                                        snapshotUs=snapshot.get("atUs"))
                        updates[key].update(featureCoverage=coverage,
                            indicators=dict(status="live" if coverage["sigmaReady"] else "warming"))
                    else:
                        selected = (reserve_books or {}) if getattr(engine, 'book_policy', None) else books
                        engine.tick(market, selected, feed, data, labels, now)
                except Exception as exc:
                    self.errors[key] = f"{type(exc).__name__}: {exc}"
                finally:
                    engine.defer_flush = None
                    if updates[key] and key not in submitted:
                        engine.public_state = dict(engine.public_state, **updates[key])
                    timing[key] = perf_counter()-started
        wait_started = perf_counter()

    @property
    def needs_execution_metadata(self):
        return any(d.get('executionProfile') for d in self.definitions)

    def open_markets(self):
        markets = [market for engine in self.engines.values() for market in engine.open_markets()]
        return markets + (self.candle.open_markets() if self.candle else []) + (self.clock.open_markets() if self.clock else [])

    def journal_sources(self):
        return {key: engine.journal for key, engine in self.engines.items()}

    def combination_sources(self):
        configs = {d['batchId']:d for d in self.definitions}
        return [dict(source=key, journal=engine.journal, definitions=list(engine.specs.values()),
                     executionProfile=configs[key].get('executionProfile'),
                     retryPolicy=configs[key].get('retryPolicy'),
                     fingerprint=engine.fingerprint, label=engine.batch_label,
                     executionDelayMs=getattr(engine, "execution_delay_ms", 300))
                for key, engine in self.engines.items()]

    def state(self, view="full", source="inventory", *, snapshot_writer=False):
        if snapshot_writer:
            # The disk snapshot only serializes published rows. Copy headers
            # here, not thousands of nested positions under the market lock.
            return dict(batches=[dict(e.public_state) for e in self.engines.values()],
                        errors=dict(self.errors), enabled=bool(self.engines),
                        historyReplay=False, sharedObservations=True)
        if view == 'inventory' and source.startswith('rank:'):
            # Capture references under the monitor lock. project_state trims
            # them after releasing it. Keep failed definitions visible too.
            rows = [engine.public_state for engine in self.engines.values()]
            for definition in self.definitions:
                key = definition['batchId']
                if key not in self.engines:
                    rows.append(dict({k: v for k, v in definition.items() if k in BATCH_METADATA},
                                     newFamily=definition.get('catalog') == 'new-methods-v1',
                                     enabled=False, failure=self.errors.get(key, '批次启动失败')))
            return dict(batches=rows, errors=dict(self.errors), enabled=bool(self.engines),
                        historyReplay=False, sharedObservations=True)
        selected = self.engines.get(source)
        group = selected.public_state.get("executionGroupId") if selected is not None else None
        opportunity = selected.public_state.get('opportunityGroup') if selected is not None else None
        def metadata(engine):
            state = engine.public_state
            result = {field: value for field, value in state.items() if field in BATCH_METADATA}
            if view == "inventory" and ((group and state.get("executionGroupId") == group) or
                                       (opportunity and state.get('opportunityGroup') == opportunity)):
                result["comparisonAccounts"] = [{field: account.get(field) for field in
                    ("rule", "sizing", "startedUs", "fills", "wins", "losses", "pnl", "maxDrawdown", "maxLossStreak", "noFills")}
                    for account in state.get("accounts", [])]
            return result
        return dict(batches=[deepcopy(engine.public_state) if view == "full" or (
                        view == "inventory" and key == source) else metadata(engine)
                    for key, engine in self.engines.items()],
                    errors=dict(self.errors), enabled=bool(self.engines),
                    historyReplay=False, sharedObservations=True)

    def close(self):
        with self._tick_lock:
            self._writes.shutdown(wait=True)
            self._close()

    def _close(self):
        errors = []
        for engine in [*self.engines.values(), *filter(None, (self.candle, self.clock))]:
            try:
                engine.close()
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise errors[0]

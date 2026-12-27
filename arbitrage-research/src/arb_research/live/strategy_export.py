"""Resolve exports exclusively from application-owned strategy definitions."""
from __future__ import annotations

import hashlib
import json

from ..portable_strategy.bundle import BundleValidationError, build_bundle, sizing_definition
from .candidates.inventory import FINGERPRINT, REGISTRY


def export_strategy(state: dict, source: str, strategy_id: str, sizing: str, *, candle_manager=None) -> tuple[dict, str]:
    sizing_definition(sizing)
    if source == "t121-v1":
        from .candidates.candle_view import export_live
        return export_live(candle_manager, strategy_id, sizing)
    if source == "inventory":
        definitions, fingerprint, version = REGISTRY["strategies"], FINGERPRINT, "T087-v1"
        namespace = REGISTRY["version"]
    elif source in {"legacy", "existing-legacy", "existing-inventory"}:
        raise BundleValidationError("旧六组/旧引擎尚未适配导出；请从原81候选或已启用新批次选择")
    else:
        batch = next((row for row in state.get("paperBatches", {}).get("batches", [])
                      if row.get("batchId") == source and row.get("enabled") is True), None)
        if batch is None:
            raise LookupError("未找到已启用的纸上批次")
        if batch.get('executionProfile'):
            raise BundleValidationError('V2成交对照不改变信号；请从原策略批次导出相同策略，执行对照账本不导入实盘')
        definitions = batch.get("definitions", [])
        fingerprint, version = batch.get("fingerprint"), batch.get("definitionVersion")
        actual = hashlib.sha256(json.dumps(definitions, sort_keys=True).encode()).hexdigest()
        if fingerprint != actual:
            raise BundleValidationError("批次规则与原指纹不一致，已拒绝导出")
        namespace = f"paper-batch-v1:{source}"
    spec = next((row for row in definitions if row.get("id") == strategy_id), None)
    if spec is None:
        raise LookupError("该来源中未找到策略")
    if spec.get("mode") == "NEW":
        raise BundleValidationError("新方法候选目前仅供纸上观察，需完成独立实盘适配后才能导出")
    bundle = build_bundle(spec, source=source, account_id=f"{namespace}:{strategy_id}:{sizing}",
                          registry_fingerprint=fingerprint, definition_version=version, sizing=sizing)
    return bundle, f"{source}-{strategy_id}-{sizing}.strategy.json"

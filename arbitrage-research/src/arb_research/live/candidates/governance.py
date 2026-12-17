"""Versioned account admission policy; never changes historical money or fees."""
from __future__ import annotations

from copy import deepcopy


SAFETY_POLICY = "paper-safety-v2"
LEGACY_POLICY = "legacy-continue-after-failure-v1"
FEE_MODEL = "frozen-0.07"
EXECUTION_MODEL = "full-budget-delay300-age2000-fee0.07-v1"


def failure_stop(account: dict, now: int, enabled: bool) -> bool:
    """Stop future admission after a failed 11-level round, retaining holdings."""
    if not enabled or account.get("sizing") != "martin11" or not account.get("capLossCycles", 0):
        return False
    if account.get("failureStopped"):
        return False
    account.update(failureStopped=True, failureStoppedAtUs=now, stopped=True,
                   stopReason="11档失败", executionPolicyVersion=SAFETY_POLICY)
    return True


def metadata(account: dict, *, batch_id: str, definition_version: str,
             stop_after_failure: bool, label: str | None = None) -> dict:
    """Display metadata is additive; existing account IDs/fingerprints stay fixed."""
    return dict(batchId=batch_id, batchLabel=label or batch_id,
                definitionVersion=definition_version,
                executionModelVersion=EXECUTION_MODEL, feeModelVersion=FEE_MODEL,
                enabledAtUs=int(account.get("startedUs", 0)),
                executionPolicyVersion=account.get("executionPolicyVersion") or
                (SAFETY_POLICY if stop_after_failure else LEGACY_POLICY))


def public_account(account: dict, *, batch_id: str, definition_version: str,
                   stop_after_failure: bool, label: str | None = None, previous=None) -> dict:
    # Published snapshots are read-only. Reuse an equal, already detached JSON
    # subtree (especially a held position and its order evidence). Never share
    # mutable objects with the writer, including in-place retry updates.
    result = account.copy()
    for key, value in account.items():
        if isinstance(value, (dict, list)):
            old = previous.get(key) if previous else None
            result[key] = old if old == value else deepcopy(value)
    result.update(metadata(account, batch_id=batch_id, definition_version=definition_version,
                           stop_after_failure=stop_after_failure, label=label))
    result.setdefault("failureStopped", False)
    result.setdefault("failureStoppedAtUs", None)
    result.setdefault("stopReason", "余额不足" if account.get("stopped") else None)
    return result

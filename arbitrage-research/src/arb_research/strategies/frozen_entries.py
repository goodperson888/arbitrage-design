"""Select one original signal scenario; never invent unrecorded opportunities."""


def select_entries(entries: list[dict], where: dict) -> list[dict]:
    selected = [entry for entry in entries if all(entry.get(field) in (wanted if isinstance(wanted, list) else [wanted])
                                                 for field, wanted in where.items())]
    keys = [(entry["marketId"], entry["side"]) for entry in selected]
    if len(set(keys)) != len(keys):
        raise ValueError("重复市场/方向，请限定 strategy、odds 和延迟场景")
    return selected

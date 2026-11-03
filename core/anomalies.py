"""Pure funnel anomaly rules. None means insufficient evidence to change state."""


def _count(day, section, key):
    value = day.get(section, {}).get(key) if isinstance(day, dict) and isinstance(day.get(section), dict) else None
    return value if type(value) is int and value >= 0 else None


def evaluate(today, recent, cfg):
    """Return rule codes mapped to alert text, False (resolved), or None (unknown)."""
    settings = cfg.anomalies
    result = {"A": None, "B": None, "C": None}
    if not settings.enabled:
        return result
    seen, scanned = _count(today, "tg", "seen"), _count(today, "hh", "scanned")
    active = today.get("_active") is True or (seen is not None and seen > 0) or (scanned is not None and scanned > 0)
    days = 0
    for day in [today, *recent]:
        n, matched = _count(day, "hh", "scanned"), _count(day, "hh", "matched")
        if n is None or matched is None:
            break
        if n < settings.min_scanned or matched != 0:
            result["A"] = False
            break
        days += 1
    if days >= settings.consecutive_days:
        result["A"] = (f"⚠️ HH: 0 мэтчей {days} дн при scanned≥{settings.min_scanned}. "
                       "Опусти порог / поправь HH-поиск")
    if not cfg.hh.screen_enabled:
        result["B"] = False
    elif active and scanned is not None:
        result["B"] = ("⚠️ HH: 0 просмотрено за активный день — проверь логин HH / завис скрининг"
                       if scanned == 0 else False)
    if active and seen is not None:
        result["C"] = "⚠️ TG: 0 постов за активный день — проверь каналы/связь" if seen == 0 else False
    return result


def detect(today: dict, recent: list[dict], cfg) -> list[str]:
    return [value for value in evaluate(today, recent, cfg).values() if isinstance(value, str)]

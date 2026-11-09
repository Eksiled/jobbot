"""Pure Telegram autopilot decisions and shadow comparison."""
import re
from collections import Counter
from datetime import UTC, datetime, timedelta

from core.relocation import (
    autopilot_relocation_block,
    has_relocation,
    relocation_verdict,
    work_format,
)

_MASS = re.compile(
    r"\b(?:массов\w*\s+(?:\w+\s+)?(?:подбор|найм|наём|рекрутинг|набор)\w*|"
    r"подбор\s+линейного\s+персонала|mass\s+(?:\w+\s+)?(?:hiring|recruit\w*)|"
    r"high[- ]volume\s+(?:hiring|recruit\w*)|volume\s+hiring)\b", re.I,
)
_NEG = re.compile(r"(?:\b(?:не|без|no|not)\s+|\bnon-)$", re.I)
_REMOTE_NEG = re.compile(
    r"\b(?:not\s+(?:a\s+)?remote|no\s+remote|non-remote|"
    r"remote\s+не\s+рассматрива\w*|remote\s+is\s+not\s+(?:possible|available)|"
    r"(?:не|без)\s+удал[её]н\w*|удал[её]нк\w*\s+нет|"
    r"удал[её]нн\w*\s+(?:(?:работа|формат)\s+)?не\s+"
    r"(?:предусмотрен\w*|рассматрива\w*|возмож\w*))\b", re.I,
)


def is_mass_hiring(text: str) -> bool:
    return any(not _NEG.search(text[:match.start()]) for match in _MASS.finditer(text or ""))


def remote_negated(text: str) -> bool:
    return bool(_REMOTE_NEG.search(text or ""))


def pre_score_block(text: str, candidate_location: str) -> str | None:
    if is_mass_hiring(text):
        return "массовый подбор"
    fmt = work_format(text)
    negated = remote_negated(text)
    if (fmt == 'remote' and not negated) or has_relocation(text):
        return None
    reason = autopilot_relocation_block(relocation_verdict(text, candidate_location))
    if reason:
        return reason
    if negated:
        return "удалёнки нет (в тексте отрицание)"
    if fmt == 'unclear':
        return "формат работы не указан (нужна удалёнка или релокация)"
    return "офис/гибрид без явной релокации"


def in_quiet_hours(hour: int, start: int, end: int) -> bool:
    if start == end:
        return False
    return start <= hour < end if start < end else hour >= start or hour < end


def owner_decision(outreach_status, created_at_iso, now_utc, silence_days):
    if outreach_status == 'sent':
        return 'yes'
    if outreach_status == 'declined':
        return 'no'
    if outreach_status not in (None, 'pending', 'deferred'):
        return None
    try:
        created = datetime.fromisoformat(created_at_iso)
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=UTC)
        return 'no' if now_utc - created >= timedelta(days=silence_days) else None
    except (TypeError, ValueError, OverflowError):
        return None


def shadow_stats(rows, now_utc, silence_days) -> dict:
    would_send = decided = agreed = missed = blocked = capped = 0
    reasons = Counter()
    for row in rows:
        verdict = row['verdict']
        decision = owner_decision(row['outreach_status'], row['vacancy_created_at'], now_utc, silence_days)
        if verdict == 'send':
            would_send += 1
            if decision is not None:
                decided += 1
                agreed += decision == 'yes'
        elif verdict in ('block', 'cap'):
            missed += decision == 'yes'
            if verdict == 'block':
                blocked += 1
                reason = row['reason']
                if reason:
                    reasons[reason] += 1
            else:
                capped += 1
    return {'would_send': would_send, 'decided': decided, 'agreed': agreed,
            'precision': agreed / decided if decided else None, 'missed': missed,
            'blocked': blocked, 'capped': capped, 'top_reasons': reasons.most_common(3)}


def shadow_ready(stats, min_samples, target) -> bool:
    return stats['decided'] >= min_samples and stats['precision'] is not None and stats['precision'] >= target


def effective_mode(autopilot_cfg, stopped: bool) -> str:
    if stopped:
        return 'off'
    mode = autopilot_cfg.tg_outreach_mode
    return mode if mode != 'off' else ('on' if autopilot_cfg.tg_outreach else 'off')

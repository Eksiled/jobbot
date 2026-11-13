"""Pure catalog classification helpers."""
from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime

from core.direction import DIRECTIONS, _distinct_posts

KINDS = ("channel", "chat", "personal", "bot", "unavailable")
PURPOSES = ("vacancies", "aggregator", "news_content", "ads_spam", "other")
LIVENESS = ("active_30d", "active_90d", "dead", "no_data")
JUNK_PURPOSES = ("ads_spam", "other", "news_content")


def liveness(post_dates: list[int], last_post_ts: str | None, *, now: datetime,
             active_days: int = 30, recent_days: int = 90) -> str:
    """Classify activity from the most recent available post date."""
    dates = []
    for timestamp in post_dates:
        try:
            dates.append(datetime.fromtimestamp(timestamp, UTC))
        except (ValueError, TypeError, OverflowError, OSError):
            continue
    if last_post_ts:
        try:
            parsed = datetime.strptime(last_post_ts, "%Y-%m-%d %H:%M:%S")
            dates.append(parsed.replace(tzinfo=UTC))
        except (ValueError, TypeError):
            pass
    if not dates:
        return "no_data"
    age = (now - max(dates)).total_seconds() / 86400
    return "active_30d" if age <= active_days else "active_90d" if age <= recent_days else "dead"


def build_prompt(username: str, title: str | None, peer_type: str | None, posts: list[str]) -> str:
    """Build a classification prompt from source metadata and distinct posts."""
    samples = "\n\n".join(post[:500] for post in _distinct_posts(posts)[:6])
    return (
        "Classify this Telegram source. Return JSON only: "
        '{"kind": ..., "purpose": ..., "direction": ...}.\n'
        "kind: channel = editorial/broadcast channel; chat = group where many members post; "
        "personal = a person's own blog/account about themselves, their services or life; "
        "bot = Telegram bot.\n"
        "purpose: vacancies = mostly individual job openings in any profession with direct "
        "application contacts; aggregator = mostly reposted jobs linking to third-party sites "
        "or job boards instead of direct contacts; news_content = news, articles, education, "
        "career advice or blog content; ads_spam = advertising, scams, crypto pumps, services "
        "for sale, adult content or mass spam; other = anything else.\n"
        f"direction: for vacancies or aggregator choose one of {', '.join(DIRECTIONS)}; "
        "otherwise null.\n"
        f"Username: {username}\nTitle: {title or ''}\nPeer type: {peer_type or 'unknown'}\n"
        f"Posts:\n{samples}"
    )


def parse_labels(answer: str) -> dict | None:
    """Parse and validate a classification response, or return None."""
    decoder = json.JSONDecoder()
    for index, char in enumerate(answer):
        if char != "{":
            continue
        try:
            data, _ = decoder.raw_decode(answer[index:])
        except ValueError:
            continue
        if not isinstance(data, dict):
            return None
        kind, purpose, direction = (data.get(key) for key in ("kind", "purpose", "direction"))
        kind = kind.strip().lower() if isinstance(kind, str) else None
        purpose = purpose.strip().lower() if isinstance(purpose, str) else None
        direction = direction.strip().lower() if isinstance(direction, str) else direction
        if kind not in KINDS[:-1] or purpose not in PURPOSES:
            return None
        if purpose not in ("vacancies", "aggregator"):
            direction = None
        elif direction is not None and direction not in DIRECTIONS:
            return None
        return {"kind": kind, "purpose": purpose, "direction": direction}
    return None


def resolve_kind(llm_kind: str, peer_type: str | None, username: str) -> str:
    """Resolve source kind using the known peer type."""
    if peer_type == "chat":
        return "chat"
    return llm_kind


def summarize(labels: list[dict]) -> dict:
    """Summarize label distributions and the share considered junk."""
    result = {field: dict(Counter(row.get(field) for row in labels))
              for field in ("kind", "purpose", "liveness")}
    result["purpose_direction"] = dict(Counter(
        row.get("purpose_direction") for row in labels
        if row.get("purpose") in ("vacancies", "aggregator")))
    junk = sum(row.get("purpose") in JUNK_PURPOSES or row.get("liveness") == "dead"
               or row.get("kind") == "personal" for row in labels)
    result["junk"] = junk
    result["junk_share"] = junk / len(labels) if labels else 0
    classified = [row for row in labels if row.get("kind") is not None]
    classified_junk = sum(row.get("purpose") in JUNK_PURPOSES or row.get("liveness") == "dead"
                          or row.get("kind") == "personal" for row in classified)
    result["unclassified"] = len(labels) - len(classified)
    result["junk_share_classified"] = classified_junk / len(classified) if classified else 0
    return result

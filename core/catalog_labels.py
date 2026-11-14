"""Pure catalog classification helpers."""
from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime
from urllib.parse import urlsplit

from core.direction import DIRECTIONS, _distinct_posts

KINDS = ("channel", "chat", "personal", "bot", "unavailable")
PURPOSES = ("vacancies", "aggregator", "news_content", "ads_spam", "other")
LIVENESS = ("active_30d", "active_90d", "dead", "no_data")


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


def _normalized(text):
    return ' '.join(text.lower().split())


def _fresh_distinct(pool: dict):
    """Yield (post | None, text): pool posts newest first, then plain pool texts,
    skipping texts already seen after whitespace/case normalization. Deterministic."""
    def tie_breaker(post):
        urls = tuple(item['url'] for item in (post.get('links') or []) +
                     (post.get('buttons') or []) if isinstance(item, dict)
                     and isinstance(item.get('url'), str))
        return str(post.get('id')), _normalized(post['text']), post['text'], urls

    posts = [post for post in pool.get('posts', []) if isinstance(post, dict)
             and isinstance(post.get('text'), str) and post['text'].strip()]
    # Stable secondary ordering also resolves otherwise identical normalized texts.
    posts.sort(key=tie_breaker)
    posts.sort(key=lambda post: (post.get('date') is not None, post.get('date') or 0), reverse=True)
    seen = set()
    for post in posts:
        key = _normalized(post['text'])
        if key not in seen:
            seen.add(key)
            yield post, post['text']
    for text in pool.get('texts', []):
        if not isinstance(text, str) or not text.strip() or _normalized(text) in seen:
            continue
        seen.add(_normalized(text))
        yield None, text


def sample_posts(pool: dict, *, limit: int = 20, max_chars: int = 500) -> list[str]:
    """Newest distinct post texts of a pool aggregate for `channel_catalog.sample_posts`
    (no `Links:` line), each cut to `max_chars`."""
    if limit <= 0:
        return []
    samples = []
    for _, text in _fresh_distinct(pool):
        samples.append(text[:max_chars])
        if len(samples) == limit:
            break
    return samples


def select_samples(pool: dict, *, limit: int = 6) -> list[str]:
    """Select the freshest distinct post texts and their linked hosts."""
    if limit <= 0:
        return []
    samples = []
    for post, text in _fresh_distinct(pool):
        hosts = []
        post = post or {}
        for item in (post.get('links') or []) + (post.get('buttons') or []):
            if not isinstance(item, dict) or not isinstance(item.get('url'), str):
                continue
            try:
                url = urlsplit(item.get('url', ''))
                host = url.hostname
            except ValueError:
                continue
            if not host:
                continue
            if host == 't.me':
                segment = next((part for part in url.path.split('/') if part), '')
                if segment:
                    host += '/' + segment
            if host not in hosts:
                hosts.append(host)
                if len(hosts) == 5:
                    break
        sample = text[:500]
        if hosts:
            sample += '\nLinks: ' + ', '.join(hosts)
        samples.append(sample)
        if len(samples) == limit:
            break
    return samples


def build_prompt(username: str, title: str | None, peer_type: str | None, posts: list[str]) -> str:
    """Build a classification prompt from source metadata and distinct posts."""
    samples = "\n\n".join(post[:800] for post in _distinct_posts(posts)[:6])
    mixed_example = (
        'A source posting jobs in many professions has purpose=vacancies '
        '(or aggregator) and direction=mixed.\n' if 'mixed' in DIRECTIONS else ''
    )
    return (
        "Classify this Telegram source. Return JSON only: "
        '{"kind": ..., "purpose": ..., "direction": ...}.\n'
        f'"kind" must be exactly one of: {", ".join(KINDS[:-1])}.\n'
        f'"purpose" must be exactly one of: {", ".join(PURPOSES)}.\n'
        f'"direction" must be exactly one of: {", ".join(DIRECTIONS)}, or null.\n'
        'These values are valid ONLY for "direction", never for "purpose": '
        f'{", ".join(d for d in DIRECTIONS if d not in PURPOSES)}.\n'
        f'{mixed_example}'
        "kind: channel = editorial/broadcast channel; chat = group where many members post; "
        "personal = a person's own blog/account about themselves, their services or life; "
        "bot = Telegram bot.\n"
        "purpose: vacancies = mostly individual job openings in any profession with direct "
        "application contacts; aggregator = mostly reposted jobs linking to third-party sites "
        "or job boards instead of direct contacts; news_content = news, articles, education, "
        "career advice or blog content; ads_spam = advertising, scams, crypto pumps, services "
        "for sale, adult content or mass spam; other = anything else.\n"
        "A Links: line lists hosts the post links to. Aggregators link out to third-party "
        "sites or job boards; t.me/@ contacts are direct contacts.\n"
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
    """Summarize label distributions and individual junk criteria."""
    result = {field: dict(Counter(row.get(field) for row in labels))
              for field in ("kind", "purpose", "liveness")}
    result["purpose_direction"] = dict(Counter(
        row.get("purpose_direction") for row in labels
        if row.get("purpose") in ("vacancies", "aggregator")))
    result["junk_criteria"] = {
        **{value: sum(row.get("purpose") == value for row in labels)
           for value in ("ads_spam", "news_content", "other")},
        "personal": sum(row.get("kind") == "personal" for row in labels),
        **{value: sum(row.get("liveness") == value for row in labels)
           for value in ("dead", "no_data")},
        "unclassified": sum(row.get("kind") is None for row in labels),
    }
    return result

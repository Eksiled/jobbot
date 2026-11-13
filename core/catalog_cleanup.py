"""Pure classification and summaries for catalog cleanup."""
import logging
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta

REASONS = ("dead", "dead_nodata", "spam", "no_jobs", "network", "aggregator")
DEFAULT_REASONS = tuple(reason for reason in REASONS if reason != "dead_nodata")
SPAM_MIN_POSTS = 5
EXAMPLE_FIELDS = ("username", "title", "posts_seen", "job_posts", "spam_share",
                  "last_post_ts", "tier", "direction")


def _parse_timestamp(row: Mapping, *, warn: bool = True) -> tuple[datetime | None, bool]:
    timestamp = row.get("last_post_ts")
    if timestamp is None or timestamp == "":
        return None, False
    try:
        return datetime.fromisoformat(timestamp), False
    except (ValueError, TypeError):
        if warn:
            logging.getLogger(__name__).warning(
                "Unparseable last_post_ts for %s: %r", row.get("username"), timestamp)
        return None, True


def classify_junk(row: Mapping, *, now: datetime, network: frozenset[str] = frozenset(),
                  aggregator: frozenset[str] = frozenset(),
                  dead_days: int = 90, spam_min: float = 0.5,
                  spam_min_posts: int = SPAM_MIN_POSTS,
                  no_jobs_min_posts: int = 30, _warn_timestamp: bool = True) -> list[str]:
    reasons = []
    posts = row.get("posts_seen")
    jobs = row.get("job_posts")
    timestamp = row.get("last_post_ts")
    parsed, _ = _parse_timestamp(row, warn=_warn_timestamp)
    if posts == 0:
        if timestamp is None or timestamp == "":
            reasons.append("dead_nodata")
        else:
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                if parsed < now - timedelta(days=dead_days):
                    reasons.append("dead")
    spam = row.get("spam_share")
    if (isinstance(posts, int) and not isinstance(posts, bool) and posts >= spam_min_posts
            and spam is not None and spam >= spam_min):
        reasons.append("spam")
    if posts is not None and posts >= no_jobs_min_posts and jobs == 0:
        reasons.append("no_jobs")
    if (isinstance(posts, int) and not isinstance(posts, bool) and posts > 0 and jobs == 0
            and (row.get("username") or "").lstrip("@").lower() in network):
        reasons.append("network")
    if (row.get("username") or "").strip().lstrip("@").lower() in aggregator:
        reasons.append("aggregator")
    return reasons


def parse_network_list(text: str) -> frozenset[str]:
    names = set()
    for line in text.splitlines():
        name = line.strip().lower()
        if not name or name.startswith("#"):
            continue
        for prefix in ("https://t.me/", "t.me/"):
            if name.startswith(prefix):
                name = name[len(prefix):]
                break
        name = name.lstrip("@")
        if name:
            names.add(name)
    return frozenset(names)


def summarize(rows: Iterable[Mapping], *, now: datetime,
              network: frozenset[str] = frozenset(), aggregator: frozenset[str] = frozenset(), dead_days: int = 90,
              spam_min: float = 0.5, spam_min_posts: int = SPAM_MIN_POSTS,
              no_jobs_min_posts: int = 30,
              examples: int = 10, warn_unparsed: bool = True) -> dict:
    result = {"total": 0, "skipped_non_candidate": 0,
              "counts": dict.fromkeys(REASONS, 0),
              "examples": {reason: [] for reason in REASONS},
              "overlaps": Counter(), "union": 0, "matches": {}, "unparsed_ts": 0,
              "unparsed_values": []}
    for item in sorted((dict(row) for row in rows), key=lambda row: row.get("username") or ""):
        result["total"] += 1
        _, unparsed = _parse_timestamp(item, warn=warn_unparsed)
        if unparsed:
            result["unparsed_ts"] += 1
            result["unparsed_values"].append((item.get("username"), item.get("last_post_ts")))
        if item.get("status") != "candidate":
            result["skipped_non_candidate"] += 1
            continue
        reasons = classify_junk(item, now=now, network=network, aggregator=aggregator, dead_days=dead_days,
                                spam_min=spam_min, spam_min_posts=spam_min_posts,
                                no_jobs_min_posts=no_jobs_min_posts,
                                _warn_timestamp=False)
        if not reasons:
            continue
        result["union"] += 1
        result["matches"][item["username"]] = reasons
        if len(reasons) >= 2:
            result["overlaps"][tuple(sorted(reasons))] += 1
        for reason in reasons:
            result["counts"][reason] += 1
            if len(result["examples"][reason]) < examples:
                result["examples"][reason].append({key: item.get(key) for key in EXAMPLE_FIELDS})
    result["overlaps"] = dict(result["overlaps"])
    return result

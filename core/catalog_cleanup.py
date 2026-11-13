"""Pure classification and summaries for catalog cleanup."""
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta

REASONS = ("dead", "dead_nodata", "spam", "no_jobs", "network")
EXAMPLE_FIELDS = ("username", "title", "posts_seen", "job_posts", "spam_share",
                  "last_post_ts", "tier", "direction")


def classify_junk(row: Mapping, *, now: datetime, network: frozenset[str] = frozenset(),
                  dead_days: int = 90, spam_min: float = 0.5,
                  no_jobs_min_posts: int = 30) -> list[str]:
    reasons = []
    posts = row.get("posts_seen")
    jobs = row.get("job_posts")
    timestamp = row.get("last_post_ts")
    if posts == 0:
        if timestamp is None or timestamp == "":
            reasons.append("dead_nodata")
        else:
            try:
                parsed = datetime.fromisoformat(timestamp)
            except (ValueError, TypeError):
                parsed = None
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                if parsed < now - timedelta(days=dead_days):
                    reasons.append("dead")
    spam = row.get("spam_share")
    if spam is not None and spam >= spam_min:
        reasons.append("spam")
    if posts is not None and posts >= no_jobs_min_posts and jobs == 0:
        reasons.append("no_jobs")
    if (isinstance(posts, int) and not isinstance(posts, bool) and posts > 0 and jobs == 0
            and (row.get("username") or "").lstrip("@").lower() in network):
        reasons.append("network")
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
              network: frozenset[str] = frozenset(), dead_days: int = 90,
              spam_min: float = 0.5, no_jobs_min_posts: int = 30,
              examples: int = 10) -> dict:
    result = {"total": 0, "skipped_non_candidate": 0,
              "counts": dict.fromkeys(REASONS, 0),
              "examples": {reason: [] for reason in REASONS},
              "overlaps": Counter(), "union": 0, "matches": {}}
    for item in sorted((dict(row) for row in rows), key=lambda row: row.get("username") or ""):
        result["total"] += 1
        if item.get("status") != "candidate":
            result["skipped_non_candidate"] += 1
            continue
        reasons = classify_junk(item, now=now, network=network, dead_days=dead_days,
                                spam_min=spam_min, no_jobs_min_posts=no_jobs_min_posts)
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

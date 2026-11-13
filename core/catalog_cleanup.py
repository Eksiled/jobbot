"""Pure classification and summaries for catalog cleanup."""
import logging
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta

REASONS = ("dead", "dead_nodata", "spam", "no_jobs", "network", "aggregator",
           "unavailable", "ads_spam", "news_content", "other", "personal", "bot",
           "aggregator_label")
LABEL_REASONS = ("unavailable", "ads_spam", "news_content", "other", "personal", "bot",
                 "aggregator_label")
# Label-based reasons and dead_nodata are opt-in via --reasons.
DEFAULT_REASONS = tuple(reason for reason in REASONS
                        if reason != "dead_nodata" and reason not in LABEL_REASONS)
SPAM_MIN_POSTS = 5
# Label reasons that a high observed job share overrides (numbers contradict the label).
JOB_SHARE_GUARD = 0.3
JOB_SHARE_MIN_POSTS = 5
JOB_SHARE_GUARDED = frozenset({"news_content", "ads_spam", "other", "personal"})
EXAMPLE_FIELDS = ("username", "title", "posts_seen", "job_posts", "spam_share",
                  "last_post_ts", "tier", "direction", "kind", "purpose", "liveness")


def _norm(username: object) -> str:
    return str(username or "").strip().lstrip("@").lower()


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
                  aggregator_allow: frozenset[str] = frozenset(),
                  dead_days: int = 90, spam_min: float = 0.5,
                  spam_min_posts: int = SPAM_MIN_POSTS,
                  no_jobs_min_posts: int = 30,
                  with_posts: frozenset[str] | None = None,
                  job_share_guard: float = JOB_SHARE_GUARD,
                  job_share_min_posts: int = JOB_SHARE_MIN_POSTS,
                  _warn_timestamp: bool = True) -> list[str]:
    """with_posts: normalized usernames with readable preview posts; None = unknown."""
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
    kind, purpose, liveness = row.get("kind"), row.get("purpose"), row.get("liveness")
    protected = (purpose == "vacancies" and liveness in ("active_30d", "active_90d")
                 and kind in ("channel", "chat", "personal"))
    if row.get("labeled_at") and not protected:
        label_start = len(reasons)
        if liveness == "dead" and "dead" not in reasons:
            reasons.insert(0, "dead")
        # kind NULL is also written on labeler failures, so require proof of no posts.
        if not kind and with_posts is not None and _norm(row.get("username")) not in with_posts:
            reasons.append("unavailable")
        if purpose in ("ads_spam", "news_content", "other"):
            reasons.append(purpose)
        if kind in ("personal", "bot"):
            reasons.append(kind)
        if purpose == "aggregator" and _norm(row.get("username")) not in aggregator_allow:
            reasons.append("aggregator_label")
        if _job_share_contradicts(posts, jobs, job_share_guard, job_share_min_posts):
            reasons[label_start:] = [reason for reason in reasons[label_start:]
                                     if reason not in JOB_SHARE_GUARDED]
    return reasons


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _job_share_contradicts(posts: object, jobs: object, guard: float, min_posts: int) -> bool:
    """True when observed posts show enough vacancies to distrust a content label."""
    if not (_is_count(posts) and _is_count(jobs)) or posts < min_posts or posts <= 0:
        return False
    return jobs / posts >= guard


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
              network: frozenset[str] = frozenset(), aggregator: frozenset[str] = frozenset(),
              aggregator_allow: frozenset[str] = frozenset(), dead_days: int = 90,
              spam_min: float = 0.5, spam_min_posts: int = SPAM_MIN_POSTS,
              no_jobs_min_posts: int = 30, with_posts: frozenset[str] | None = None,
              job_share_guard: float = JOB_SHARE_GUARD,
              job_share_min_posts: int = JOB_SHARE_MIN_POSTS,
              examples: int = 10, warn_unparsed: bool = True) -> dict:
    result = {"total": 0, "skipped_non_candidate": 0,
              "counts": dict.fromkeys(REASONS, 0),
              "examples": {reason: [] for reason in REASONS},
              "overlaps": Counter(), "union": 0, "matches": {}, "unparsed_ts": 0,
              "unparsed_values": [], "shortlist": []}
    for item in sorted((dict(row) for row in rows), key=lambda row: row.get("username") or ""):
        result["total"] += 1
        _, unparsed = _parse_timestamp(item, warn=warn_unparsed)
        if unparsed:
            result["unparsed_ts"] += 1
            result["unparsed_values"].append((item.get("username"), item.get("last_post_ts")))
        if item.get("status") != "candidate":
            result["skipped_non_candidate"] += 1
            continue
        reasons = classify_junk(item, now=now, network=network, aggregator=aggregator,
                                aggregator_allow=aggregator_allow, dead_days=dead_days,
                                spam_min=spam_min, spam_min_posts=spam_min_posts,
                                no_jobs_min_posts=no_jobs_min_posts,
                                with_posts=with_posts, job_share_guard=job_share_guard,
                                job_share_min_posts=job_share_min_posts,
                                _warn_timestamp=False)
        if not reasons:
            continue
        result["union"] += 1
        result["matches"][item["username"]] = reasons
        if item.get("tier") == "shortlist":
            result["shortlist"].append(({key: item.get(key) for key in EXAMPLE_FIELDS}, reasons))
        if len(reasons) >= 2:
            result["overlaps"][tuple(sorted(reasons))] += 1
        for reason in reasons:
            result["counts"][reason] += 1
            if len(result["examples"][reason]) < examples:
                result["examples"][reason].append({key: item.get(key) for key in EXAMPLE_FIELDS})
    result["overlaps"] = dict(result["overlaps"])
    return result

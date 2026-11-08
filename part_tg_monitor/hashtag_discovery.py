"""Pure rules for public hashtag search results."""
from __future__ import annotations

import re
from collections import defaultdict

from core.catalog import catalog_tier, channel_quality, job_signal, looks_like_job_post
from core.direction import MARKERS, _kw_hit
from part_tg_monitor.channel_onboard import normalize


def clean_tag(raw):
    tag = (raw or '').strip().lstrip('#').lower()
    return tag if re.fullmatch(r'\w{1,64}', tag) else None


def next_tag(tags, index):
    cleaned = [tag for raw in tags if (tag := clean_tag(raw))]
    return (cleaned[index % len(cleaned)], (index + 1) % len(cleaned)) if cleaned else (None, index)


def direction_tag_lists(cfg, directions: list[str]) -> dict[str, list[str]]:
    """Return configured tag lists for directions with at least one valid tag."""
    result = {}
    for direction in directions:
        tags = cfg.tags if direction == cfg.target_direction else cfg.direction_tags.get(direction, [])
        if any(clean_tag(tag) for tag in tags):
            result[direction] = tags
    return result


def target_shares(active: list[str], weights: dict) -> dict[str, float]:
    """Normalize configured weights over eligible directions."""
    if not active:
        return {}
    effective = {d: weights.get(d, 1 / len(active)) for d in active}
    total = sum(effective.values())
    return {d: weight / total for d, weight in effective.items()}


def pick_direction(active: list[str], weights: dict, calls_today: dict[str, int]) -> str | None:
    """Pick the greatest deficit against the target share of the next call."""
    if not active:
        return None
    shares = target_shares(active, weights)
    total_calls = sum(calls_today.get(d, 0) for d in active)
    return max(active, key=lambda d: shares[d] * (total_calls + 1)
               - calls_today.get(d, 0))


def post_rows(messages, chats):
    by_id = {chat.id: chat for chat in chats}
    rows = []
    for msg in messages:
        cid = getattr(getattr(msg, 'peer_id', None), 'channel_id', None)
        chat = by_id.get(cid)
        date = getattr(msg, 'date', None)
        rows.append(dict(channel_id=cid, access_hash=getattr(chat, 'access_hash', None),
                         username=(getattr(chat, 'username', None) or '').lower(),
                         title=getattr(chat, 'title', None), msg_id=msg.id,
                         date=date.isoformat() if date else None, views=getattr(msg, 'views', None),
                         text=getattr(msg, 'message', '') or '',
                         is_broadcast=bool(getattr(chat, 'broadcast', False))))
    return rows


def norm_text(text):
    return re.sub(r'\W+', ' ', (text or '').lower())[:120]


def broadcast_keys(rows, min_channels=3):
    channels = defaultdict(set)
    for row in rows:
        channels[norm_text(row.get('text', ''))].add(row.get('channel_id') or row.get('username'))
    return {key for key, names in channels.items() if len(names) >= min_channels}


def direction_hit(text, direction):
    body = re.sub(r'#\w+', ' ', text or '')
    return any(_kw_hit(body, marker) for marker in MARKERS[direction])


def real_rows(rows, *, min_views=20, broadcast_min_channels=3, min_job_signal=1,
              direction=None):
    spam = broadcast_keys(rows, broadcast_min_channels)
    return [row for row in rows if (row.get('views') or 0) > min_views
            and norm_text(row.get('text', '')) not in spam
            and job_signal(row.get('text', '')) >= min_job_signal
            and (direction is None or direction_hit(row.get('text', ''), direction))]


def channel_candidates(rows, real, broadcast_min_channels=3):
    spam = broadcast_keys(rows, broadcast_min_channels)
    groups = defaultdict(list)
    good = defaultdict(list)
    for row in rows:
        groups[row['channel_id']].append(row)
    for row in real:
        good[row['channel_id']].append(row)
    result = []
    for cid, selected in good.items():
        first = selected[0]
        name = normalize(first.get('username'))
        if not first.get('is_broadcast') or not name:
            continue
        all_rows = groups[cid]
        result.append(dict(username=name, channel_id=cid, access_hash=first.get('access_hash'),
                           title=first.get('title'), posts_seen=len(all_rows),
                           job_posts=sum(looks_like_job_post(r['text']) for r in selected),
                           real_posts=len(selected),
                           avg_views=sum(r.get('views') or 0 for r in all_rows) / len(all_rows),
                           spam_share=sum(norm_text(r.get('text', '')) in spam for r in all_rows)
                           / len(all_rows)))
    return result


def score_candidate(candidate):
    score = channel_quality(job_posts=candidate['job_posts'], posts_seen=candidate['posts_seen'],
                            avg_views=candidate['avg_views'], posts_per_day=None)
    return score, catalog_tier(score, spam_share=candidate['spam_share'])


def select_new(candidates, *, catalog_names, monitored, removed, queued):
    excluded = {normalize(x if isinstance(x, str) else x['username'])
                for group in (catalog_names, monitored, removed, queued) for x in group}
    result = []
    for candidate in sorted(candidates, key=lambda c: (-c['real_posts'], -c['avg_views'])):
        name = normalize(candidate['username'])
        if name and name not in excluded:
            result.append(candidate)
            excluded.add(name)
    return result


def attribute_quota(before, page_remains):
    proof = False
    drops = 0
    for after in page_remains:
        if before is not None and after is not None:
            if after < before:
                drops += before - after
            elif before > 0 and after == before:
                proof = True
        before = after
    if proof:
        return 'ok', drops
    return ('paid', 0) if drops else ('unknown', 0)


def calls_left(calls_today, daily_cap):
    return max(0, daily_cap - calls_today)


def enqueue_room(enqueued_today, cap):
    return max(0, cap - enqueued_today)

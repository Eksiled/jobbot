"""Pure rules for the separate-account catalog collector."""
from __future__ import annotations

import warnings
from datetime import UTC, date, datetime

from core.direction import DIRECTIONS
from part_tg_monitor.hashtag_discovery import (
    channel_candidates,
    clean_tag,
    real_rows,
    score_candidate,
    select_new,
)


def load_tag_map(data):
    if not isinstance(data, dict) or not isinstance(data.get('directions'), dict):
        raise ValueError('directions must be a mapping')
    result, seen = {}, {}
    for direction, tags in data['directions'].items():
        if direction not in DIRECTIONS:
            raise ValueError(f'unknown direction: {direction}')
        if not isinstance(tags, list):
            raise ValueError(f'tags for {direction} must be a list')
        result[direction] = []
        for raw in tags:
            tag = clean_tag(raw) if isinstance(raw, str) else None
            if tag is None:
                warnings.warn(f'invalid tag skipped: {raw!r}', stacklevel=2)
                continue
            if tag in seen and seen[tag] != direction:
                raise ValueError(f'tag {tag!r} belongs to multiple directions')
            if tag not in seen:
                result[direction].append(tag)
                seen[tag] = direction
    return result


def tag_plan(tag_map, directions=None):
    if directions is not None:
        unknown = set(directions) - set(tag_map)
        if unknown:
            raise ValueError(f'unknown direction filter: {sorted(unknown)}')
    return [(direction, tag) for direction, tags in tag_map.items()
            if directions is None or direction in directions for tag in tags]


def rotate(plan, index, count):
    if count < 0:
        raise ValueError('count must be nonnegative')
    if not plan:
        return [], index
    return [plan[(index + i) % len(plan)] for i in range(count)], (index + count) % len(plan)


def tag_result(rows, direction, catalog_names):
    real = real_rows(rows, direction=direction)
    candidates = channel_candidates(rows, real)
    new = None if catalog_names is None else select_new(
        candidates, catalog_names=catalog_names, monitored=[], removed=[], queued=[])
    dates = sorted(row['date'] for row in rows if row.get('date'))
    def channel(r):
        return r.get('channel_id') or r.get('username')

    return {'posts': len(rows), 'channels': len({channel(r) for r in rows if channel(r)}),
            'oldest': dates[0] if dates else None, 'newest': dates[-1] if dates else None,
            'zero_view_share': sum((r.get('views') or 0) <= 1 for r in rows) / len(rows) if rows else 0,
            'real_posts': len(real), 'real_channels': len({channel(r) for r in real if channel(r)}),
            'new_channels': None if new is None else len(new),
            'new_usernames': None if new is None else [c['username'] for c in new],
            'candidates': new}


def verdict(result, min_new=1):
    if result['new_channels'] is None:
        return 'unknown'
    if result['new_channels'] >= min_new:
        return 'keep'
    if result['zero_view_share'] >= 0.8 and not result['real_posts']:
        return 'spam'
    return 'dead'


def catalog_fields(candidate, direction):
    score, tier = score_candidate(candidate)
    return {**{key: candidate[key] for key in ('title', 'channel_id', 'posts_seen', 'job_posts',
                                                'avg_views', 'spam_share')},
            'source': 'tg_hashtag2', 'direction': direction, 'quality_score': score, 'tier': tier}


def daily_calls_left(state, today, cap):
    today = today.isoformat() if isinstance(today, date) else today
    return max(0, cap - (state.get('calls', 0) if state.get('date') == today else 0))


def flood_blocked(state, now):
    value = state.get('flood_until')
    if not value:
        return False
    until = datetime.fromisoformat(value)
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    return until > now

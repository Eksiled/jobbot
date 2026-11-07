"""Pure selection and pacing rules for Telegram channel onboarding."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class JoinOutcome(Enum):
    JOINED = 'joined'
    ALREADY_MEMBER = 'already_member'
    JOIN_FAILED = 'join_failed'
    FLOOD = 'flood'
    NOT_RESOLVED = 'not_resolved'
    REMOVED = 'removed'


@dataclass
class JoinResult:
    outcome: JoinOutcome
    entity: object = None
    error: str | None = None
    settings_ok: bool = False
    join_attempt_failed: bool = False
    join_ambiguous: bool = False


def normalize(username):
    return (username or '').strip().lstrip('@').lower()


def detect_manual_unsubscribes(active_push_rows, dialog_usernames, *, dialog_ids=(), max_share=0.5):
    dialogs = {normalize(name) for name in dialog_usernames if normalize(name)}
    rows = list(active_push_rows)
    ids = set(dialog_ids)
    gone = [normalize(row['username']) for row in rows
            if normalize(row['username']) not in dialogs
            and not ('peer_id' in row.keys() and row['peer_id'] is not None
                     and row['peer_id'] in ids)]
    if not dialogs or (len(gone) >= 3 and len(gone) > max_share * len(rows)):
        return [], True
    return gone, False


def classify_unlisten(username, onboard_rows, monitored, extra_channels, config_channels=()):
    name = normalize(username)
    row = next((item for item in onboard_rows if normalize(item['username']) == name), None)
    active = row is not None and row['status'] == 'active'
    if not active and name not in {normalize(item) for item in monitored}:
        return None
    if name in {normalize(item) for item in config_channels}:
        return 'stop_keep'
    if active and row['mode'] == 'pull':
        return 'stop'
    if active and row['mode'] == 'push':
        return 'stop_keep' if row['was_member'] else 'leave'
    if row is not None and row['was_member']:
        return 'stop_keep'
    if name in {normalize(item) for item in extra_channels}:
        return 'leave'
    return 'stop_keep'


def select_candidates(catalog_rows, monitored, removed, already_queued):
    excluded = {normalize(x) for x in monitored} | {normalize(x) for x in removed}
    excluded |= {normalize(x if isinstance(x, str) else x['username']) for x in already_queued}
    result = []
    for row in catalog_rows:
        name = normalize(row['username'])
        if name and name not in excluded:
            result.append(row)
            excluded.add(name)
    return result


def assign_modes(candidates, push_count):
    return [(normalize(row['username']), 'push' if i < push_count else 'pull',
             row['quality_score']) for i, row in enumerate(candidates)]


def may_process(attempts_today, daily_cap, in_flood):
    return not in_flood and attempts_today < daily_cap


def cached_pull(row):
    return (row['mode'] == 'pull' and row['peer_id'] is not None
            and row['access_hash'] is not None)


def may_activate(row, attempts_today, daily_cap, in_flood):
    return bool(row) and not in_flood and (cached_pull(row) or attempts_today < daily_cap)


def pull_pause(delay_range, requests_per_min, rng):
    return max(rng.uniform(*delay_range), 60 / requests_per_min)


def silent_pull_rows(rows, last_relevant, cutoff, read_ok=None):
    from datetime import datetime

    def old(value):
        try:
            return bool(value) and datetime.fromisoformat(value) < cutoff
        except (TypeError, ValueError):
            return False

    result = []
    for row in rows:
        if read_ok is not None and row['username'] not in read_ok:
            continue
        if row['mode'] != 'pull' or row['status'] != 'active' or not old(row['done_at']):
            continue
        latest = last_relevant.get(normalize(row['username']))
        if latest is None or old(latest):
            result.append(row)
    return result


def next_tick_seconds(tick_minutes, jitter_minutes, rng):
    return max(0, (tick_minutes + rng.uniform(-jitter_minutes, jitter_minutes)) * 60)


def next_onboard_action(start, available):
    kinds = ('activation', 'settings', 'requested')
    for offset in range(len(kinds)):
        index = (start + offset) % len(kinds)
        if kinds[index] in available:
            return kinds[index], (index + 1) % len(kinds)
    return None, start


def cleanup_sets(onboard_rows, extra_channels):
    known = {normalize(row['username']) for row in onboard_rows}
    queue = {normalize(row['username']) for row in onboard_rows
             if row['status'] == 'active'
             and (row['mode'] == 'pull' or not row['was_member'])}
    legacy = {normalize(name) for name in extra_channels if normalize(name)} - known
    return queue, legacy


def progress_text(counts, total):
    push = counts.get(('push', 'active'), 0)
    pull = counts.get(('pull', 'active'), 0)
    queued = sum(n for (_, status), n in counts.items() if status in ('queued', 'joining'))
    failed = sum(n for (_, status), n in counts.items() if status == 'failed')
    requested = sum(n for (_, status), n in counts.items() if status == 'requested')
    total -= sum(n for (_, status), n in counts.items() if status == 'left')
    return (f'Подключено {push + pull} из {total} '
            f'(push {push} — подписка, pull {pull} — чтение без подписки)'
            f' · ждут подключения {queued} · ждут одобрения заявки {requested}'
            f' · ошибок {failed}')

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

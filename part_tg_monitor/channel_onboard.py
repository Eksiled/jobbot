"""Pure selection and pacing rules for Telegram channel onboarding."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import Enum

from core.text_match import kw_pattern
from part_tg_monitor.filtering import generic_vacancy, union_keywords

log = logging.getLogger(__name__)

EXISTING_SUBS_KEY = 'existing_subs_state'


def parse_existing_state(raw):
    try:
        state = json.loads(raw) if raw else {}
        if not isinstance(state, dict):
            raise ValueError('invalid subscription state')
    except (ValueError, TypeError):
        log.warning('Invalid existing subscription state', exc_info=True)
        state = {}
    queue = state.get('queue', [])
    done = state.get('done', {})
    listened = state.get('listened', [])
    valid_queue = []
    if isinstance(queue, list):
        for item in queue:
            if (isinstance(item, dict) and isinstance(item.get('username'), str)
                    and item['username'].strip() and type(item.get('peer_id')) is int
                    and type(item.get('access_hash')) is int
                    and item.get('stage') in ('about', 'read')
                    and isinstance(item.get('title'), str)
                    and (item.get('direction') is None or isinstance(item.get('direction'), str))
                    and type(item.get('attempts')) is int and item['attempts'] >= 0):
                valid_queue.append(item)
            else:
                log.warning('Invalid existing subscription queue item')
    else:
        log.warning('Invalid existing subscription queue')
    if not isinstance(done, dict) or not isinstance(listened, list):
        log.warning('Invalid existing subscription results')
    elif (any(not isinstance(k, str) or not isinstance(v, str) for k, v in done.items())
          or any(not isinstance(n, str) for n in listened)):
        log.warning('Invalid existing subscription result item')
    if 'notify' in state and not isinstance(state['notify'], bool):
        log.warning('Invalid existing subscription notification flag')
    day = state.get('day')
    try:
        if day is not None and (not isinstance(day, str) or date.fromisoformat(day).isoformat() != day):
            raise ValueError('invalid day')
    except ValueError:
        log.warning('Invalid existing subscription day')
        day = None
    def names(key):
        value = state.get(key, [])
        if not isinstance(value, list) or any(not isinstance(n, str) or not n for n in value):
            log.warning('Invalid existing subscription %s', key)
            return []
        return list(dict.fromkeys(value))
    checked = names('checked') if day is not None else []
    pending = names('pending')
    pending_fail = {}
    failures = state.get('pending_fail', {})
    if not isinstance(failures, dict):
        log.warning('Invalid existing subscription pending failures')
        failures = {}
    for key, failure in failures.items():
        try:
            if (not isinstance(key, str) or not key or not isinstance(failure, dict)
                    or type(failure.get('attempts')) is not int or failure['attempts'] < 1
                    or not isinstance(failure.get('next_at'), str)):
                raise ValueError('invalid pending failure')
            next_at = datetime.fromisoformat(failure['next_at'])
            if next_at.tzinfo is None or next_at.utcoffset() != timedelta(0):
                raise ValueError('pending failure time is not UTC')
        except (ValueError, OverflowError):
            log.warning('Invalid existing subscription pending failure for %r', key)
            continue
        if key in pending:
            pending_fail[key] = {'attempts': failure['attempts'], 'next_at': next_at.isoformat()}
    return {'queue': valid_queue,
            'done': {k: v for k, v in done.items() if isinstance(k, str) and isinstance(v, str)}
                    if isinstance(done, dict) else {},
            'listened': [n for n in listened if isinstance(n, str)] if isinstance(listened, list) else [],
            'notify': state.get('notify') is True,
            'reported': [n for n in state.get('reported', []) if isinstance(n, str)]
                        if isinstance(state.get('reported'), list) else [],
            'day': day, 'checked': checked, 'pending': pending, 'pending_fail': pending_fail}


def existing_enqueue(state, profile_key) -> bool:
    if profile_key in state['pending']:
        return False
    state['pending'].append(profile_key)
    return True


def existing_pending_next_at(now, attempts, tick_minutes, max_minutes):
    minimum = max(1, tick_minutes)
    cap = max(minimum, max_minutes)
    delay = minimum
    for _ in range(min(attempts - 1, cap.bit_length())):
        delay = min(cap, delay * 2)
        if delay == cap:
            break
    return now + timedelta(minutes=delay)


def existing_pending_due(failure, now):
    return failure is None or datetime.fromisoformat(failure['next_at']) <= now


def job_words_match(text, words):
    body = (text or '').casefold().replace('ё', 'е')
    for word in words:
        word = word.strip().casefold().replace('ё', 'е')
        if not word:
            continue
        prefix = word.endswith('*')
        word = word[:-1] if prefix else word
        if word and re.search(r'(?<!\w)' + re.escape(word) + (r'\w*' if prefix else r'(?!\w)'), body):
            return True
    return False


def existing_words_match(text, words, profile_words):
    body = (text or '').replace('ё', 'е').replace('Ё', 'Е')
    return job_words_match(body, words) or any(
        kw_pattern(word.replace('ё', 'е').replace('Ё', 'Е')).search(body)
        for word in profile_words if word.strip())


def existing_channels(entities, excluded=()):
    known = {normalize(name) for name in excluded}
    result = []
    for entity in entities:
        name = normalize(getattr(entity, 'username', None))
        if (name and name not in known and getattr(entity, 'broadcast', False)
                and not getattr(entity, 'megagroup', False)
                and getattr(entity, 'access_hash', None) is not None
                and getattr(entity, 'id', None) is not None):
            result.append(entity)
            known.add(name)
    return result


def existing_verdict(posts, *, now, min_posts, min_job_share, spam_cutoff,
                     aggregator_streak, employer_hosts, allow_channels, username,
                     active_days, recent_days):
    from core.catalog import aggregator_streak as streak
    from core.catalog import is_aggregator, job_rate
    from core.catalog_labels import liveness
    from part_tg_monitor.post_search import ad_share

    text_posts = [p for p in posts if (p.get('text') or '').strip()]
    if len(text_posts) < min_posts:
        return 'too_few'
    dates = [p['date'] for p in posts if isinstance(p.get('date'), (int, float))]
    if liveness(dates, None, now=now, active_days=active_days, recent_days=recent_days) not in (
            'active_30d', 'active_90d'):
        return 'dead'
    if job_rate([p['text'] for p in text_posts]) < min_job_share:
        return 'low_jobs'
    if ad_share(text_posts) >= spam_cutoff:
        return 'spam'
    if (normalize(username) not in {normalize(n) for n in allow_channels}
            and is_aggregator(streak(posts, employer_hosts=employer_hosts),
                              min_streak_exclusive=aggregator_streak)):
        return 'aggregator'
    return 'ok'


def existing_report_text(listened, queued):
    from part_tg_monitor.post_search import channels_word

    parts = []
    if listened:
        parts.append(f"Твои подписки: уже слушаю {len(listened)} {channels_word(len(listened))} с вакансиями из каталога: "
                     + ', '.join('@' + n for n in listened) + '.')
    if queued:
        parts.append(f'Ещё {queued} {channels_word(queued)} по названию или описанию похожи на вакансии — проверю их в фоне по одному и пришлю итог.')
    return ' '.join(parts) or 'Подходящих подписок не нашёл.'


def existing_summary_text(state):
    """Summary of the current batch only: verdicts already reported are skipped."""
    reported = set(state.get('reported', ()))
    names = [n for n in state['listened'] if n not in reported]
    verdicts = [v for k, v in state['done'].items() if k not in reported]
    failed = sum(v not in ('ok', 'gave_up') for v in verdicts)
    gave_up = sum(v == 'gave_up' for v in verdicts)
    result = ('Проверка твоих подписок завершена. Добавил в прослушку: '
            + (', '.join('@' + n for n in names) if names else 'нет каналов')
            + f'. Не подошли: {failed}.')
    if gave_up:
        result += f' Не удалось проверить: {gave_up} — попробую при следующем запуске.'
    return result


def existing_finish(state, verdict):
    item = state['queue'].pop(0)
    state['done'][item['username']] = verdict


def existing_retry(state, max_attempts):
    item = state['queue'].pop(0)
    item['attempts'] += 1
    if item['attempts'] >= max_attempts:
        state['done'][item['username']] = 'gave_up'
        return True
    state['queue'].append(item)
    return False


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
    requested = row is not None and row['status'] == 'requested'
    if not active and not requested and name not in {normalize(item) for item in monitored}:
        return None
    if name in {normalize(item) for item in config_channels}:
        return 'stop_keep'
    if requested:
        return 'request'
    if active and row['mode'] == 'pull':
        return 'leave' if row_may_leave(row) else 'stop'
    if active and row['mode'] == 'push':
        return 'stop_keep' if row['was_member'] else 'leave'
    if row is not None and row['was_member']:
        return 'stop_keep'
    if name in {normalize(item) for item in extra_channels}:
        return 'leave'
    return 'stop_keep'


def was_requested(row):
    """Отметка «на канал подавали заявку» (#164): `requested_at` остаётся в строке и после
    истечения срока / одобрения — по ней бот отличает свою заявку от подписки владельца."""
    return 'requested_at' in row.keys() and row['requested_at'] is not None


def is_expired_request(row):
    """Pull-строка с отметкой заявки — заявка истекла (Р1): не считается «новым» каналом."""
    return row['mode'] == 'pull' and row['status'] != 'requested' and was_requested(row)


def row_may_leave(row):
    """Можно ли отписаться от канала при /cleanup и /unlisten. Подписку владельца
    (`was_member`) не трогаем; чистый pull — подписки нет; pull с отметкой заявки — её
    могли одобрить уже после срока (О2), тогда подписка бота есть."""
    if row is None:
        return True
    if row['was_member']:
        return False
    return row['mode'] != 'pull' or row['status'] == 'requested' or was_requested(row)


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


def _optional(row, key):
    return row[key] if key in row.keys() else None


def words_pattern(words):
    """One compiled alternation for a word set with `kw_pattern` semantics
    (word-boundary prefix match, class A). Empty set -> None (neutral)."""
    words = [word for word in dict.fromkeys((word or '').strip() for word in words) if word]
    if not words:
        return None
    # Every kw_pattern starts with \b; factoring it out keeps the semantics and lets
    # the engine skip non-boundary positions once instead of once per word.
    branches = [kw_pattern(word).pattern.removeprefix(r'\b') for word in words]
    firsts = ''.join(sorted({re.escape(word[0]) for word in words}))
    return re.compile(r'\b(?=[' + firsts + r'])(?:' + '|'.join(branches) + ')',
                      re.IGNORECASE | re.UNICODE)


def _sample_texts(row):
    """Parsed `sample_posts`: (texts, valid). NULL -> ([], True); broken -> ([], False)."""
    raw = _optional(row, 'sample_posts')
    if raw is None:
        return [], True
    try:
        texts = json.loads(raw)
    except (TypeError, ValueError):
        return [], False
    if not isinstance(texts, list) or not all(isinstance(text, str) for text in texts):
        return [], False
    return texts, True


def _word_match(row, pattern):
    """(title_hit, post_share, valid, has_samples); has_samples = non-empty valid list."""
    texts, valid = _sample_texts(row)
    if pattern is None:
        return False, 0.0, valid, bool(texts)
    name = normalize(row['username']).replace('_', ' ')
    title_hit = pattern.search(f"{_optional(row, 'title') or ''} {name}") is not None
    share = (sum(pattern.search(text) is not None for text in texts) / len(texts)
             if texts else 0.0)
    return title_hit, share, valid, bool(texts)


def word_match(row, pattern):
    """(title_hit, post_share): profile word in title/username (`_` = space) and the
    share of sample posts containing any profile word. No pattern/samples -> neutral."""
    title_hit, share, _, _ = _word_match(row, pattern)
    return title_hit, share


_TIER_RANK = {'shortlist': 0, 'keep': 1}


def _rank(rows, pattern, priorities, weak_min_posts, invalid, *, drop_unmatched=False):
    """Ranked rows and the number dropped. `drop_unmatched` (general bucket): a row WITH
    sample posts and no profile word in title/username or in any post is dropped; rows
    without samples (NULL / empty / broken JSON) stay. No pattern -> nothing dropped."""
    ranks = {domain: i for i, domain in reversed(list(enumerate(priorities)))}
    keyed, dropped = [], 0
    for row in rows:
        title_hit, share, valid, has_samples = _word_match(row, pattern)
        if not valid:
            invalid.append(normalize(row['username']))
        if (drop_unmatched and pattern is not None and has_samples
                and not title_hit and share == 0):
            dropped += 1
            continue
        weak = (_optional(row, 'kind') == 'chat'
                and (_optional(row, 'posts_seen') or 0) < weak_min_posts)
        keyed.append(((weak, not title_hit, -share,
                       ranks.get(_optional(row, 'domain'), len(priorities)),
                       _TIER_RANK.get(_optional(row, 'tier'), 2),
                       -(_optional(row, 'quality_score') or 0), normalize(row['username'])), row))
    keyed.sort(key=lambda item: item[0])
    return [row for _, row in keyed], dropped


def starter_set(candidates, directions, *, words=None, domain_priority=None,
                targeted_per_direction, general_count, weak_min_posts):
    """Starter channels for onboarding: `targeted_per_direction` rows whose
    `purpose_direction` equals each profile direction plus `general_count` rows with
    `purpose_direction='mixed'`; a direction's shortage goes to the general quota.
    General rows must be relevant to the profile: a 'mixed' row with sample posts is
    taken only if a 'mixed' profile word hits its title/username or at least one post;
    rows without samples yet (NULL / empty / broken JSON) are taken by quality as before.
    A general shortfall is allowed (no other fallback). Empty 'mixed' word set -> no
    filtering. Targeted buckets are not filtered.
    Returns (assigned, breakdown, dropped): assigned = [(username, 'push', quality_score)],
    targeted buckets in direction order, then general; breakdown = {direction: n, 'mixed': n};
    dropped = 'mixed' rows excluded as irrelevant to the profile words."""
    directions = [d for d in dict.fromkeys(directions) if d and d != 'mixed']
    buckets = {direction: [] for direction in directions}
    general = []
    seen = set()
    for row in candidates:
        name = normalize(row['username'])
        if not name or name in seen:
            continue
        seen.add(name)
        direction = _optional(row, 'purpose_direction')
        if direction in buckets:
            buckets[direction].append(row)
        elif direction == 'mixed':
            general.append(row)
    words = words or {}
    priority = domain_priority or {}
    invalid = []
    chosen, breakdown, shortage = [], {}, 0
    for direction in directions:
        ordered, _ = _rank(buckets[direction], words_pattern(words.get(direction) or ()),
                           priority.get(direction) or (), weak_min_posts, invalid)
        taken = ordered[:targeted_per_direction]
        shortage += targeted_per_direction - len(taken)
        chosen.extend(taken)
        breakdown[direction] = len(taken)
    ordered, dropped = _rank(general, words_pattern(words.get('mixed') or ()),
                             priority.get('mixed') or (), weak_min_posts, invalid,
                             drop_unmatched=True)
    taken = ordered[:general_count + shortage]
    chosen.extend(taken)
    breakdown['mixed'] = len(taken)
    if invalid:
        log.warning('[onboard] sample_posts не JSON-массив строк у %d каналов (считаю без '
                    'постов): %s', len(invalid), ', '.join(sorted(invalid)[:5]))
    return ([(normalize(row['username']), 'push', _optional(row, 'quality_score'))
             for row in chosen], breakdown, dropped)


# #150 К6: стартовые каналы после анкеты. Состояние — JSON в kv:
# {"directions": [...направления, получившие целевые...], "general": true|false,
#  "profiles": {профиль: направление, под которое ему уже подключён набор}}.
STARTER_META_KEY = 'onboard_starter'


def parse_starter_state(raw):
    """Starter state from meta. NULL -> nothing given yet. Broken JSON -> class B: not
    a verdict "nothing given" — treat general as already given (never duplicate it)."""
    if raw is None:
        return {'directions': [], 'general': False, 'profiles': {}}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        data = None
    if not isinstance(data, dict):
        log.warning('[onboard] битое состояние стартовых каналов %r — общие повторно не даю', raw)
        return {'directions': [], 'general': True, 'profiles': {}}

    directions = data.get('directions')
    directions = [d for d in directions if isinstance(d, str)] if isinstance(directions, list) else []
    profiles = data.get('profiles')
    profiles = ({key: value for key, value in profiles.items()
                 if isinstance(key, str) and isinstance(value, str)}
                if isinstance(profiles, dict) else {})
    return {'directions': directions, 'general': bool(data.get('general', True)),
            'profiles': profiles}


def prune_starter_profiles(state, profile_keys):
    """Drop deleted / renamed profiles from the starter state (finding 5)."""
    keys = set(profile_keys)
    return {**state, 'profiles': {key: value for key, value in state['profiles'].items()
                                  if key in keys}}


def starter_same_profile(state, profile_key, direction):
    """This profile already got the set for THIS direction (2б); a changed direction
    on a repeated questionnaire is not "the same" (Жа)."""
    return state['profiles'].get(profile_key) == direction


def starter_quota(state, direction, *, targeted, general):
    """(targeted, general) quotas for one profile's starter run, or None if nothing is
    due. A direction gets its targeted quota once; the general quota is given once per
    installation (the first profile); a later profile's targeted shortage is still
    filled from general rows inside `starter_set` (rows already queued are excluded)."""
    targeted_due = 0 if direction in state['directions'] else targeted
    general_due = 0 if state['general'] else general
    if not targeted_due and not general_due:
        return None
    return targeted_due, general_due


def starter_state_after(state, direction, profile_key, *, targeted_given, general_given):
    """State after a starter run: a direction / the general quota counts as given only
    if at least one channel of that kind was actually queued; the profile is recorded
    once its direction is covered (to tell "this profile" from "another profile")."""
    directions = list(state['directions'])
    if targeted_given and direction not in directions:
        directions.append(direction)
    profiles = dict(state['profiles'])
    if direction in directions:
        profiles[profile_key] = direction
    return {'directions': directions, 'general': bool(state['general'] or general_given),
            'profiles': profiles}


def split_starter(assigned, breakdown, direction):
    """`starter_set` output -> (targeted names, general names): targeted rows come first."""
    names = [name for name, _, _ in assigned]
    count = (breakdown or {}).get(direction, 0)
    return names[:count], names[count:]


def starter_same_profile_text():
    """Report when the questionnaire of the same profile is confirmed again (2б)."""
    return ('Каналы под этот профиль уже подключены — новых не добавляю. '
            'Добрать ещё — командой /channels.')


def starter_already_text(direction_name):
    """Report when another profile of the same direction already got the set (2а)."""
    return (f'Стартовые каналы под направление «{direction_name}» уже подключены для другого '
            'твоего профиля — новых не добавляю, этот профиль будет читать те же каналы. '
            'Добрать ещё — командой /channels.')


def starter_report_text(targeted, general, direction_name, *, tick_minutes, daily_cap):
    """Report for the user after the questionnaire summary: lists of channels."""
    if not targeted and not general:
        return ('Новых стартовых каналов под твой профиль не нашлось — '
                'добрать вручную можно командой /channels.')
    lines = [f'Подключаю стартовые каналы: {len(targeted) + len(general)}. '
             'Сначала все поставлю на чтение без подписки, потом подпишусь на них в фоне '
             f'по одному — не чаще раза в {tick_minutes} мин и не больше {daily_cap} в день.']
    if targeted:
        lines.append(f'\nПод направление «{direction_name}» ({len(targeted)}):')
        lines.extend('• @' + name for name in targeted)
    if general:
        lines.append(f'\nОбщие ({len(general)}):')
        lines.extend('• @' + name for name in general)
    lines.append('\nХод подключения — /channels_status, добрать ещё — /channels.')
    return '\n'.join(lines)


def counts_as_join_attempt(outcome):
    """A join result spends a daily-cap slot only if a join request may have reached
    Telegram: an own subscription (found in dialogs) or a removed channel sends none."""
    return outcome not in (JoinOutcome.ALREADY_MEMBER, JoinOutcome.REMOVED)


def final_catch_up(row):
    """Push row joined from pull that still needs its one catch-up pull read."""
    return 'join_state' in row.keys() and row['join_state'] == 'final_read'


def join_step(result_outcome, error, permanent_errors):
    """What the background join of a pull starter row does with the join result:
    'push' — member now, switch to live reading after one catch-up pull read;
    'paused' — Telegram subscription limit; 'requested' — join request sent, wait for
    approval like the regular queue (Ла); 'stop' — never join, keep reading pull;
    'retry' — transient, try later (FloodWait backoff is set by the I/O layer)."""
    if result_outcome in (JoinOutcome.JOINED, JoinOutcome.ALREADY_MEMBER):
        return 'push'
    if error == 'ChannelsTooMuchError':
        return 'paused'
    if error == 'InviteRequestSentError':
        return 'requested'
    if (result_outcome == JoinOutcome.REMOVED
            or (result_outcome != JoinOutcome.FLOOD and error in permanent_errors)):
        return 'stop'
    return 'retry'


def may_process(attempts_today, daily_cap, in_flood):
    return not in_flood and attempts_today < daily_cap


def cached_pull(row):
    return (row['mode'] == 'pull' and row['peer_id'] is not None
            and row['access_hash'] is not None)


def expired_request_fields(row):
    """Заявка не одобрена в срок: канал на чтение без подписки. `done_at` не ставим и в
    счётчик «+N новых» такая строка не попадает (Р1, см. `is_expired_request`)."""
    cached = row['peer_id'] is not None and row['access_hash'] is not None
    return {'mode': 'pull', 'join_state': None, 'last_error': 'request_expired',
            'status': 'active' if cached else 'queued'}


def may_activate(row, attempts_today, daily_cap, in_flood):
    return bool(row) and not in_flood and (cached_pull(row) or attempts_today < daily_cap)


def pull_pause(delay_range, requests_per_min, rng):
    return max(rng.uniform(*delay_range), 60 / requests_per_min)


def has_recent_generic_vacancy(posts, cutoff, filter_cfg, profiles):
    """Check dated posts against the generic channel liveness signal
    (keywords = union of all profiles' filter_keywords)."""
    from datetime import UTC, datetime

    cutoff = cutoff.replace(tzinfo=UTC) if cutoff.tzinfo is None else cutoff.astimezone(UTC)

    for created_at, text in posts:
        try:
            published = datetime.fromisoformat(created_at)
        except (TypeError, ValueError):
            continue
        published = published.replace(tzinfo=UTC) if published.tzinfo is None else published.astimezone(UTC)
        if published >= cutoff and generic_vacancy(text or '', filter_cfg, profiles):
            return True
    return False


def silent_pull_rows(rows, last_relevant, cutoff, read_ok=None, *, recent_posts=None, filter_cfg=None,
                     profiles=None):
    from datetime import datetime

    if recent_posts is not None and not union_keywords(profiles):
        # Нет ни одного ключа профиля: живость канала оценить нечем -> ничего не
        # снимаем (класс B: отсутствие данных не вердикт «канал молчит»).
        return []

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
        if recent_posts is not None and has_recent_generic_vacancy(
                recent_posts.get(normalize(row['username']), ()), cutoff, filter_cfg, profiles):
            continue
        if latest is None or old(latest):
            result.append(row)
    return result


def next_tick_seconds(tick_minutes, jitter_minutes, rng):
    return max(0, (tick_minutes + rng.uniform(-jitter_minutes, jitter_minutes)) * 60)


def next_onboard_action(start, available):
    kinds = ('activation', 'settings', 'requested', 'join')
    for offset in range(len(kinds)):
        index = (start + offset) % len(kinds)
        if kinds[index] in available:
            return kinds[index], (index + 1) % len(kinds)
    return None, start


def cleanup_sets(onboard_rows, extra_channels):
    known = {normalize(row['username']) for row in onboard_rows}
    queue = {normalize(row['username']) for row in onboard_rows
             if row['status'] == 'requested' or (row['status'] == 'active'
             and (row['mode'] == 'pull' or not row['was_member']))}
    legacy = {normalize(name) for name in extra_channels if normalize(name)} - known
    return queue, legacy


def _progress_counts(counts, total):
    push = counts.get(('push', 'active'), 0)
    pull = counts.get(('pull', 'active'), 0)
    queued = sum(n for (_, status), n in counts.items() if status in ('queued', 'joining'))
    failed = sum(n for (_, status), n in counts.items() if status == 'failed')
    requested = sum(n for (_, status), n in counts.items() if status == 'requested')
    total -= sum(n for (_, status), n in counts.items() if status == 'left')
    return push, pull, queued, requested, failed, total


def progress_text(counts, total):
    push, pull, queued, requested, failed, total = _progress_counts(counts, total)
    return (f'Подключено {push + pull} из {total} '
            f'(push {push} — подписка, pull {pull} — чтение без подписки)'
            f' · ждут подключения {queued} · ждут одобрения заявки {requested}'
            f' · ошибок {failed}')


_GAVE_UP_REASONS = {
    'ChannelPrivateError': 'канал закрыт',
    'UsernameNotOccupiedError': 'канал не найден',
    'UsernameInvalidError': 'канал не найден',
    'ChannelInvalidError': 'канал недоступен',
}


def gave_up_line(gave_up):
    """«Не удалось подписаться: …» for the completion notice: [(username, reason)] grouped
    by a readable reason; the attempts ceiling / transient errors -> «читаю без подписки»."""
    groups = {}
    for name, reason in gave_up:
        groups.setdefault(_GAVE_UP_REASONS.get(reason, 'читаю без подписки'), []).append(name)
    parts = [', '.join('@' + name for name in names) + ' — ' + label
             for label, names in groups.items()]
    return 'Не удалось подписаться: ' + '; '.join(parts) if parts else ''


def completion_text(new, counts, total, gave_up=()):
    """`gave_up` — [(username, reason)] starter channels the bot did not join (3а, Зб)."""
    push, pull, queued, requested, failed, _ = _progress_counts(counts, total)
    delta = f'+{new} новых · ' if type(new) is int else ''
    text = (f'Онбординг каналов завершён: {delta}всего на чтении {push + pull} · ошибок {failed}\n'
            f'Подробно: push {push} — подписка, pull {pull} — чтение без подписки'
            f' · ждут подключения {queued} · ждут одобрения заявки {requested}')
    if gave_up:
        text += '\n' + gave_up_line(gave_up)
    return text

"""Pure rules for discovery from global post search."""
from __future__ import annotations

import html
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from core.catalog import DEFAULT_EMPLOYER_HOSTS, aggregator_streak
from part_tg_monitor.channel_onboard import normalize
from part_tg_monitor.filtering import generic_vacancy as generic_vacancy
from part_tg_monitor.filtering import work_format
from part_tg_monitor.hashtag_discovery import broadcast_keys, norm_text


def phrase_matches(text, query):
    """Require every query word at a word boundary, allowing word suffixes."""
    words = re.findall(r'\w+', (query or '').lower().replace('ё', 'е'))
    body = (text or '').lower().replace('ё', 'е')
    return bool(words) and all(re.search(r'\b' + re.escape(word) + r'\w*', body)
                               for word in words)


def aggregate_hits(rows, filter_cfg, *, profiles, monitored=(), queued=(), removed=(), rejected=(),
                   min_views=20, broadcast_min_channels=3):
    """Group eligible hits, excluding known channels and cross-channel relays."""
    excluded = {normalize(item if isinstance(item, str) else item['username'])
                for group in (monitored, queued, removed, rejected) for item in group}
    spam = broadcast_keys(rows, broadcast_min_channels)
    groups = defaultdict(list)
    for row in rows:
        name = normalize(row.get('username'))
        if (not name or name in excluded or not row.get('is_broadcast')
                or row.get('channel_id') is None or row.get('access_hash') is None
                or (row.get('views') or 0) <= min_views
                or norm_text(row.get('text')) in spam
                or not phrase_matches(row.get('text'), row.get('query'))
                or not generic_vacancy(row.get('text', ''), filter_cfg, profiles)):
            continue
        groups[name].append(row)
    result = []
    for name, hits in groups.items():
        # A post returned for multiple phrases is one hit, with several query matches.
        unique = {str(row.get('msg_id')): row for row in hits}
        posts = list(unique.values())
        first = posts[0]
        views = [row.get('views') or 0 for row in posts]
        result.append(dict(username=name, peer_id=first['channel_id'],
                           access_hash=first['access_hash'], title=first.get('title') or '',
                           hits=len(posts), distinct_queries=len({row['query'] for row in hits}),
                           last_hit_date=max(row.get('date') or '' for row in posts),
                           max_views=max(views), avg_views=sum(views) / len(views),
                           examples=[row['text'].splitlines()[0][:100] for row in posts[:2]]))
    return sorted(result, key=lambda c: (-c['distinct_queries'], -c['hits'], c['username']))


_AD_RE = re.compile(r'\b(?:casino|казино|freebet|фрибет|букмекер|ставки\s+на\s+спорт|'
                    r'loans?|займ|за[её]м|микрозайм)\w*', re.I)


def ad_share(posts):
    """Share of posts matching the discovery advertising pattern."""
    return sum(bool(_AD_RE.search(post.get('text', ''))) for post in posts) / len(posts) if posts else 0


def preview_stats(posts, filter_cfg, *, profiles, employer_hosts=DEFAULT_EMPLOYER_HOSTS):
    """Summarize generic vacancy, remote and advertising shares in public posts."""
    hr = [post for post in posts if generic_vacancy(post.get('text', ''), filter_cfg, profiles)]
    texts = ' '.join(post.get('text', '') for post in posts)
    ru = len(re.findall(r'[а-яё]', texts, re.I))
    en = len(re.findall(r'[a-z]', texts, re.I))
    dates = [post['date'] for post in posts if isinstance(post.get('date'), (int, float))]
    return dict(aggregator_streak=aggregator_streak(posts, employer_hosts=employer_hosts),
                posts_in_preview=len(posts), hr_vacancy_share=len(hr) / len(posts) if posts else 0,
                remote_share=sum(work_format(post.get('text', '')) == 'remote' for post in hr)
                / len(hr) if hr else 0,
                ad_share=ad_share(posts),
                language='ru' if ru > en else 'en' if en else 'other',
                last_post_date=datetime.fromtimestamp(max(dates), UTC).isoformat() if dates else None)


def preview_eligible(stats, cfg, now=None, *, aggregator_streak_max: int | None = None):
    """Apply generic preview cuts; remote share is informational only."""
    if aggregator_streak_max is not None and stats.get('aggregator_streak', 0) > aggregator_streak_max:
        return False
    if not stats['posts_in_preview'] or not stats['last_post_date']:
        return False
    date = datetime.fromisoformat(stats['last_post_date'])
    now = now or datetime.now(UTC)
    return (date >= now - timedelta(days=cfg.max_silence_days)
            and stats['hr_vacancy_share'] >= cfg.min_hr_share
            and stats['ad_share'] <= cfg.max_ad_share)


def _channel_lines(c):
    """Escaped stats line and examples for one candidate channel."""
    subscribers = c.get('subscribers') or 'неизвестно'
    tier = f" · каталог: {html.escape(str(c['tier']))}" if c.get('tier') else ''
    lines = [f"\n@{html.escape(c['username'])} · {html.escape((c.get('title') or '')[:80])} · "
             f"подписчиков: {html.escape(str(subscribers))}{tier}\n"
             f"по фразам: {c['distinct_queries']} · вакансий по профилю в превью: "
             f"{c['hr_vacancy_share']:.0%} · удалёнка: {c['remote_share']:.0%} (инфо) · "
             f"реклама: {c['ad_share']:.0%} · язык: {html.escape(str(c.get('language', 'other')))} · последний пост: "
             f"{(c.get('last_post_date') or '')[:10]}"]
    lines.extend('  ' + html.escape(example[:60]) for example in c.get('examples', [])[:2])
    return lines


def card_order(candidates, card_max):
    """Best candidates first, cut to the notification size."""
    return sorted(candidates, key=lambda c: (-c['distinct_queries'], -c['hits'],
                  -c['hr_vacancy_share'], c['username']))[:card_max]


def build_card(candidates, card_max=10):
    """Legacy approval card: escaped message text and add/reject button specifications."""
    selected = card_order(candidates, card_max)
    lines = [f'🔎 Новые каналы с вакансиями по профилю (поиск по постам): {len(selected)}']
    buttons = []
    for c in selected:
        name = c['username']
        lines.extend(_channel_lines(c))
        buttons.append([(f'➕ @{name}', f'psd:add:{name}'), (f'✖️ @{name}', f'psd:no:{name}')])
    return '\n'.join(lines), buttons


def channels_word(count):
    """Russian plural of «канал» for a count."""
    if count % 10 == 1 and count % 100 != 11:
        return 'канал'
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return 'канала'
    return 'каналов'


def build_notice(candidates, failed=None, card_max=10):
    """Auto-add notification: escaped text and one remove/retry button row per channel.

    ``failed`` maps a username to a short reason; such channels were not added and get
    a manual retry button instead of the remove button.
    """
    failed = failed or {}
    selected = card_order(candidates, card_max)
    added = sum(c['username'] not in failed for c in selected)
    lines = [f'➕ Добавил на чтение {added} {channels_word(added)} из поиска по постам:'
             if added else '⚠️ Не удалось добавить каналы из поиска по постам:']
    buttons = []
    for c in selected:
        name = c['username']
        lines.extend(_channel_lines(c))
        if name in failed:
            lines.append(f'  ⚠️ не добавлен ({html.escape(str(failed[name])[:60])})')
            buttons.append([(f'➕ @{name}', f'psd:add:{name}')])
        else:
            buttons.append([(f'🗑 убрать @{name}', f'psd:rm:{name}')])
    return '\n'.join(lines), buttons

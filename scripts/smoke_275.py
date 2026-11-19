"""Read-only discovery aggregator smoke using the installation's TGStat pool."""
import asyncio
import json
import logging
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = '#275'


class _MemoryDB:
    def __init__(self):
        self.meta = {}
        self.updates = []
        self.logs = []

    def get_meta(self, key):
        return self.meta.get(key)

    def set_meta(self, key, value):
        self.meta[key] = value

    def update_candidate(self, username, **fields):
        self.updates.append((username, fields))

    def log(self, *args, **kwargs):
        self.logs.append((args, kwargs))


def _pool(folder):
    channels = {}
    seen = {}
    for path in sorted(folder.glob('*.jsonl')):
        with path.open(encoding='utf-8') as source:
            for line in source:
                try:
                    post = json.loads(line)
                    name, ident = post['id'].rsplit('/', 1)
                    ident = int(ident)
                    if not name or not isinstance(post.get('text', ''), str):
                        continue
                    timestamp = post.get('date')
                    if timestamp is not None:
                        datetime.fromtimestamp(int(timestamp), UTC)
                except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
                    continue
                name = name.lower()
                if ident in seen.setdefault(name, set()):
                    continue
                seen[name].add(ident)
                channels.setdefault(name, []).append(post)
    return channels


def _screen_posts(posts):
    cleaned = []
    messages = []
    for post in posts:
        text = post.get('text', '')
        links = []
        entities = []
        for link in post.get('links') or []:
            anchor = link.get('text') or ''
            offset = text.find(anchor) if anchor else -1
            if offset < 0 or not link.get('url'):
                continue
            links.append(link)
            entities.append(SimpleNamespace(url=link['url'],
                                            offset=len(text[:offset].encode('utf-16-le')) // 2,
                                            length=len(anchor.encode('utf-16-le')) // 2))
        buttons = [b for b in post.get('buttons') or [] if isinstance(b, dict) and b.get('url')]
        date = datetime.fromtimestamp(int(post['date']), UTC) if post.get('date') else None
        name, ident = post['id'].rsplit('/', 1)
        cleaned.append({**post, 'id': f'{name}/{int(ident)}',
                        'date': int(date.timestamp()) if date else None, 'links': links,
                        'buttons': buttons or None})
        messages.append(SimpleNamespace(
            id=int(ident), message=text, date=date,
            entities=entities, buttons=[[SimpleNamespace(url=b['url']) for b in buttons]] if buttons else None))
    return cleaned, messages


async def _screen(install, name, posts):
    from part_tg_monitor.discovery import screen_channel

    _, messages = _screen_posts(posts)

    class Client:
        async def get_messages(self, *_args, limit, **_kwargs):
            return sorted(messages, key=lambda message: message.id, reverse=True)[:limit]

    profile = SimpleNamespace(filter_keywords=['recruiter'], role_exclude=[])
    ctx = SimpleNamespace(app=SimpleNamespace(cfg=install.cfg, profiles={'smoke': profile}),
                          tg_client=Client(), textgen=None, db=_MemoryDB(),
                          log=logging.getLogger(__name__))
    peer = {'channel_id': 1, 'access_hash': 1, 'title': name, 'subscribers': 100}
    return await screen_channel(ctx, name, peer)


async def _check_channels(install, channels):
    from core.catalog import aggregator_streak, is_aggregator
    from part_tg_monitor.channel_onboard import normalize

    cfg = install.cfg.onboard
    mismatches = []
    rejected = allowed = checked = 0
    for name in sorted(channels):
        posts = channels[name]
        if len(posts) < 6:
            continue
        if checked == 300:
            break
        checked += 1
        is_allowed = normalize(name) in cfg.aggregator_allow_channels
        selected = sorted(posts, key=lambda post: int(post['id'].rsplit('/', 1)[1]), reverse=True)
        cleaned, _ = _screen_posts(selected[:install.cfg.discovery.screen_posts])
        expected = not is_allowed and is_aggregator(
            aggregator_streak(cleaned, employer_hosts=cfg.aggregator_link_hosts),
            min_streak_exclusive=cfg.aggregator_streak)
        result = await _screen(install, name, posts)
        actual = result.get('status') == 'rejected'
        rejected += int(actual)
        allowed += int(is_allowed and not actual)
        if expected != actual or result.get('status') not in ('screened', 'rejected'):
            mismatches.append(name)
    return checked, rejected, allowed, mismatches


def check_275(install) -> list:
    from scripts import smoke_live_checks as s

    if install is None:
        return [s.skip(SECTION, 'discovery aggregator', 'installation config unavailable')]
    root = Path(install.root)
    folder = root / 'data' / 'tgstat_pool'
    channels = _pool(folder) if folder.is_dir() else {}
    if not folder.is_dir():
        results = [s.skip(SECTION, 'discovery aggregator', 'TGStat pool missing')]
    else:
        checked, rejected, allowed, mismatches = asyncio.run(_check_channels(install, channels))
        detail = f'channels checked: {checked}, aggregators rejected: {rejected}, allow-listed kept: {allowed}'
        if mismatches:
            results = [s.fail(SECTION, 'discovery aggregator', detail + '; mismatches: ' + ', '.join(mismatches[:3]))]
        elif not checked:
            results = [s.skip(SECTION, 'discovery aggregator', 'no channels with at least six posts')]
        else:
            results = [s.ok(SECTION, 'discovery aggregator', detail)]

    path = root / 'data' / 'db.sqlite'
    if not path.is_file():
        results.append(s.skip(SECTION, 'discovery database (info)', 'database missing'))
    else:
        from core.catalog import aggregator_streak, is_aggregator
        from part_tg_monitor.channel_onboard import normalize

        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            count = db.execute("SELECT COUNT(*) FROM discovered_channels WHERE status='screened' AND tier='auto'").fetchone()[0]
            row = db.execute("SELECT status, tier FROM discovered_channels WHERE lower(ltrim(username, '@'))=?",
                             ('renousconsulting',)).fetchone()
            added = db.execute("SELECT username FROM discovered_channels WHERE status='added'").fetchall()
        cfg = install.cfg.onboard
        pool = {normalize(name): posts for name, posts in channels.items()}
        aggregators = []
        no_posts = 0
        for (name,) in added:
            key = normalize(name)
            posts = pool.get(key)
            if not posts:
                no_posts += 1
            elif key not in cfg.aggregator_allow_channels and is_aggregator(
                    aggregator_streak(posts, employer_hosts=cfg.aggregator_link_hosts),
                    min_streak_exclusive=cfg.aggregator_streak):
                aggregators.append(name)
        names = ', '.join(sorted(aggregators)[:5]) or 'none'
        results.append(s.ok(SECTION, 'discovery database (info)',
                            f'screened auto: {count}; renousconsulting: {row if row else "absent"}; '
                            f'added aggregators: {len(aggregators)} ({names}); no posts: {no_posts}'))
    return results


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    from scripts import smoke_live_checks as live

    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent
    for res in check_275(live.load_install(root)):
        print(res.line())

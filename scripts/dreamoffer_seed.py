#!/usr/bin/env python3
"""Collect and extract primary channels from Dreamoffer posts."""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import sqlite3
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding='utf-8', errors='replace')
    except (AttributeError, OSError):
        pass

from part_tg_monitor import _entity_urls  # noqa: E402
from scripts.catalog_collector import catalog_names, open_catalog  # noqa: E402
from scripts.probe_hr_chats import throttle_calls, write_jsonl  # noqa: E402
from scripts.tg_hashtag import _client, _session_path  # noqa: E402

USERNAME = re.compile(r'[A-Za-z][A-Za-z0-9_]{3,30}[A-Za-z0-9]\Z')
URLS = re.compile(r'(?<![\w./@-])(?:https?://[^\s<>"\']+|(?:www\.)?(?:t\.me|telegram\.me)/[^\s<>"\']+)', re.I)
RESERVED = {'s', 'c', 'joinchat', 'share', 'addstickers', 'addemoji', 'proxy', 'socks',
            'iv', 'addlist', 'boost', 'login', 'setlanguage', 'confirmphone', 'bg', 'resolve',
            'msg', 'msg_url', 'passport', 'invoice', 'giftcode', 'premium', 'contact'}


def message_urls(msg) -> list[str]:
    text = getattr(msg, 'message', None) or ''
    urls = [m.group().rstrip('.,;:!?)]}') for m in URLS.finditer(text)]
    urls.extend(_entity_urls(msg))
    markup = getattr(msg, 'reply_markup', None)
    for row in getattr(markup, 'rows', None) or []:
        for button in getattr(row, 'buttons', None) or []:
            url = getattr(button, 'url', None)
            if url:
                urls.append(url)
    return list(dict.fromkeys(urls))


def post_record(msg) -> dict | None:
    text = getattr(msg, 'message', None) or ''
    urls = message_urls(msg)
    if not text and not urls:
        return None
    date = getattr(msg, 'date', None)
    return {'id': getattr(msg, 'id', None), 'date': date.isoformat() if date else None,
            'text': text, 'urls': urls}


def parse_channel(url, aggregator) -> str | None:
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url if '://' in url else 'https://' + url)
        if parsed.scheme.lower() not in ('http', 'https') or parsed.netloc.lower() not in (
            't.me', 'www.t.me', 'telegram.me', 'www.telegram.me'
        ):
            return None
        parts = parsed.path.strip('/').split('/')
        if parts and parts[0].lower() == 's':
            parts = parts[1:]
        if len(parts) != 2 or not re.fullmatch(r'[0-9]+', parts[1]):
            return None
        name = parts[0].lower()
        if (not USERNAME.fullmatch(parts[0]) or name in RESERVED or name.endswith('bot')
                or name == aggregator.lower().lstrip('@')):
            return None
        return name
    except ValueError:
        return None


def post_category(text) -> str | None:
    match = re.search(r'(?<!\w)#(\w+)', text or '')
    return match.group(1).lower() if match else None


def aggregate(records, aggregator, catalog_names) -> dict:
    names = None if catalog_names is None else {name.lower() for name in catalog_names}
    channels = {}
    totals = {'posts': 0, 'links_total': 0, 'tg_source_links': 0}
    for record in records:
        totals['posts'] += 1
        text = record.get('text')
        category = post_category(text if isinstance(text, str) else '')
        urls = record.get('urls')
        for url in urls if isinstance(urls, list) else []:
            totals['links_total'] += 1
            name = parse_channel(url, aggregator)
            if name is None:
                continue
            totals['tg_source_links'] += 1
            row = channels.setdefault(name, {'username': name, 'hits': 0, 'examples': [],
                                             'categories': Counter(),
                                             'in_catalog': None if names is None else name in names})
            row['hits'] += 1
            if url not in row['examples'] and len(row['examples']) < 3:
                row['examples'].append(url)
            if category:
                row['categories'][category] += 1
    rows = sorted(channels.values(), key=lambda row: (-row['hits'], row['username']))
    for row in rows:
        row['categories'] = dict(row['categories'].most_common())
    totals['unique_channels'] = len(rows)
    totals['new_channels'] = None if names is None else sum(row['in_catalog'] is False for row in rows)
    return {'totals': totals, 'channels': rows}


def stamp():
    return datetime.now(UTC).strftime('%Y%m%d_%H%M%S_%f')


def output_dir(root):
    path = root / 'data' / 'dreamoffer_seed'
    path.mkdir(parents=True, exist_ok=True)
    return path


async def read_posts(args):
    from telethon.errors import FloodWaitError

    out = output_dir(args.root)
    suffix = f'{args.channel}_{stamp()}'
    path = out / f'posts_{suffix}.jsonl'
    rows, flood, client = [], None, None
    try:
        client = await _client(_session_path(str(args.root / args.session)))
        throttle_calls(client)
        await asyncio.sleep(random.uniform(20, 40))
        entity = await client.get_entity(args.channel)
        async for message in client.iter_messages(entity, limit=args.limit):
            record = post_record(message)
            if record is not None:
                rows.append(record)
    except FloodWaitError as exc:
        flood = exc.seconds
        print(f'STOP: FloodWait {flood}s')
    finally:
        try:
            write_jsonl(path, rows)
            summary = {'count': len(rows), 'flood_wait_seconds': flood, 'file': str(path)}
            with (out / f'summary_{suffix}.json').open('x', encoding='utf-8') as output:
                json.dump(summary, output, ensure_ascii=False, indent=2)
        finally:
            if client is not None:
                await client.disconnect()
    print(f'Saved {len(rows)} posts: {path}')


def extract(args):
    records = []
    skipped = 0
    for path in args.jsonl:
        with path.open(encoding='utf-8') as source:
            for line in source:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    skipped += 1
                    continue
                if not isinstance(record, dict):
                    skipped += 1
                    continue
                records.append(record)
    if skipped:
        print(f'WARN: skipped {skipped} malformed JSONL records')
    report = aggregate(records, args.aggregator, catalog_names(args.root / args.db))
    path = output_dir(args.root) / f'report_{stamp()}.json'
    with path.open('x', encoding='utf-8') as output:
        json.dump(report, output, ensure_ascii=False, indent=2)
    print(report['totals'])
    print('username | hits | in_catalog | category')
    for row in report['channels'][:30]:
        category = next(iter(row['categories']), '-')
        print(f"{row['username']} | {row['hits']} | {row['in_catalog']} | {category}")
    print(f'Saved: {path}')


def insert_candidate(db, row):
    for attempt in range(4):
        try:
            category = next(iter(row.get('categories', {})), None)
            inserted = db.insert_hashtag_catalog_channel(row['username'], source='dreamoffer',
                                                        category=category)
            return 'inserted' if inserted else 'exists'
        except sqlite3.OperationalError as exc:
            if 'locked' not in str(exc).lower():
                raise
            db.conn.rollback()
            print(f'WARN: database locked for @{row["username"]}: {exc}')
            if attempt == 3:
                return 'locked'
            time.sleep(random.uniform(2, 5))


def insert(args):
    with args.report.open(encoding='utf-8') as source:
        report = json.load(source)
    names = catalog_names(args.root / args.db)
    if names is None:
        raise SystemExit('STOP: catalog unavailable')
    names = {name.lower() for name in names}
    rows = []
    for row in report['channels']:
        name = row['username'].lower()
        if (row.get('in_catalog') is False and row['hits'] >= args.min_hits
                and USERNAME.fullmatch(name) and name not in RESERVED
                and not name.endswith('bot') and name not in names):
            rows.append({**row, 'username': name})
            names.add(name)
    if not args.yes:
        print(f'Dry run: {len(rows)} candidates')
        for row in rows:
            print(f"@{row['username']} | {row['hits']}")
        return
    counts = Counter(inserted=0, exists=0, locked=0)
    db = open_catalog(args.root / args.db)
    try:
        for row in rows:
            outcome = insert_candidate(db, row)
            counts[outcome] += 1
            if outcome == 'locked':
                print('STOP: database lock retries exhausted')
                break
    finally:
        db.conn.close()
    print(f"inserted: {counts['inserted']}; exists: {counts['exists']}; locked: {counts['locked']}")


def bounded_limit(value):
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError('limit must be an integer') from exc
    if not 1 <= number <= 2000:
        raise argparse.ArgumentTypeError('limit must be 1..2000')
    return number


def plain_username(value):
    if not USERNAME.fullmatch(value):
        raise argparse.ArgumentTypeError('expected a plain Telegram username')
    return value


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT)
    sub = parser.add_subparsers(dest='command', required=True)
    read = sub.add_parser('read')
    read.add_argument('--session', type=Path, default=Path('data/second.session'))
    read.add_argument('--channel', type=plain_username, default='jobs_in_it_remoute')
    read.add_argument('--limit', type=bounded_limit, default=500)
    extract_parser = sub.add_parser('extract')
    extract_parser.add_argument('jsonl', nargs='+', type=Path)
    extract_parser.add_argument('--db', type=Path, default=Path('data/db.sqlite'))
    extract_parser.add_argument('--aggregator', type=plain_username, default='jobs_in_it_remoute')
    insert_parser = sub.add_parser('insert')
    insert_parser.add_argument('report', type=Path)
    insert_parser.add_argument('--min-hits', type=int, required=True)
    insert_parser.add_argument('--db', type=Path, default=Path('data/db.sqlite'))
    insert_parser.add_argument('--yes', action='store_true')
    args = parser.parse_args(argv)
    if args.command == 'insert' and args.min_hits < 1:
        parser.error('--min-hits must be positive')
    if args.command == 'read':
        try:
            _session_path(str(args.root / args.session))
        except ValueError as exc:
            parser.error(str(exc))
    return args


def main(argv=None):
    args = parse_args(argv)
    if args.command == 'read':
        asyncio.run(read_posts(args))
    elif args.command == 'extract':
        extract(args)
    else:
        insert(args)


if __name__ == '__main__':
    main()

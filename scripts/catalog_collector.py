#!/usr/bin/env python3
"""Collect hashtag search results using an authorized second Telegram account."""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import sqlite3
import sys
import tempfile
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import RLock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding='utf-8', errors='replace')
    except (AttributeError, OSError):
        pass

import yaml  # noqa: E402

from core.config import Settings  # noqa: E402
from core.db import DB  # noqa: E402
from part_tg_monitor.catalog_collector import (  # noqa: E402
    catalog_fields,
    daily_calls_left,
    flood_blocked,
    load_tag_map,
    parse_seeds,
    rollover_similar_state,
    select_similar_seeds,
    similar_candidates,
    tag_plan,
    tag_result,
    verdict,
)
from part_tg_monitor.hashtag_discovery import post_rows  # noqa: E402


def session_path(path, root):
    resolved = (root / path).resolve()
    filename = resolved.name if resolved.suffix.lower() == '.session' else resolved.name + '.session'
    if filename.casefold() == 'jobbot.session':
        raise ValueError('--session must not use the bot session')
    return str(resolved)


def catalog_names(path):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
            return {row[0] for row in conn.execute('SELECT username FROM channel_catalog') if row[0]}
    except sqlite3.Error as exc:
        print(f'WARN: catalog unavailable: {exc}')
        return None


def save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent,
                                         prefix='.collector_', delete=False) as output:
            name = output.name
            json.dump(state, output)
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def load_state(path):
    if not path.exists():
        return {'date': '', 'calls': 0, 'next_index': 0, 'flood_until': None}
    with path.open(encoding='utf-8') as source:
        state = json.load(source)
    if not isinstance(state, dict) or not isinstance(state.get('calls'), int) or state['calls'] < 0 or not isinstance(state.get('next_index'), int) or state['next_index'] < 0:
        raise ValueError('invalid collector state')
    return state


def open_catalog(path):
    # DB.__init__ performs migrations, so use the existing insert method on a
    # connection opened without schema initialization or writes to other tables.
    db = DB.__new__(DB)
    db.path = path
    db._lock = RLock()
    db.conn = sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True)
    return db


async def insert_candidate(db, candidate, direction=None, source=None):
    for attempt in range(4):
        try:
            fields = (catalog_fields(candidate, direction) if source is None else
                      {key: candidate[key] for key in ('title', 'subscribers', 'channel_id')})
            if source is not None:
                fields.update(source=source, direction=None)
            inserted = db.insert_hashtag_catalog_channel(candidate['username'], **fields)
            return 'inserted' if inserted else 'exists'
        except sqlite3.OperationalError as exc:
            if 'locked' not in str(exc).lower():
                raise
            db.conn.rollback()
            print(f'WARN: database locked for @{candidate["username"]}: {exc}')
            if attempt == 3:
                return 'locked'
            await asyncio.sleep(random.uniform(2, 5))


async def run(args, client, plan):
    from telethon.errors import FloodWaitError, RPCError
    from telethon.tl.functions.channels import CheckSearchPostsFloodRequest, SearchPostsRequest
    from telethon.tl.types import InputPeerChannel, InputPeerEmpty

    out = args.root / 'data' / 'tg_hashtag_pool'
    out.mkdir(parents=True, exist_ok=True)
    state_path = out / 'collector_state.json'
    collecting = args.cmd == 'collect'
    state = load_state(state_path)
    now = datetime.now(UTC)
    if flood_blocked(state, now):
        print(f'STOP: flood block until {state["flood_until"]}')
        return
    if collecting and not daily_calls_left(state, now.date(), args.daily_cap):
        print('STOP: daily cap reached')
        return
    if not plan:
        print('No tags selected')
        return
    try:
        previous = (await client(CheckSearchPostsFloodRequest())).remains
        if previous is None:
            raise ValueError('quota remains missing')
    except FloodWaitError as exc:
        state['flood_until'] = (datetime.now(UTC) + timedelta(seconds=exc.seconds)).isoformat()
        save_state(state_path, state)
        print(f'STOP: FloodWait {exc.seconds}s during quota check')
        return
    except Exception as exc:
        print(f'STOP: quota check failed: {exc}')
        return
    stamp = datetime.now(UTC).strftime('%Y%m%d_%H%M%S_%f')
    results, counts = [], Counter()
    reported_names = set()
    calls = 0
    db = None
    stop = False
    index = state.get('next_index', 0) % len(plan) if collecting else 0
    try:
        for _ in range(len(plan)):
            if stop or (collecting and (calls >= args.max_calls or not daily_calls_left(state, datetime.now(UTC).date(), args.daily_cap))):
                break
            direction, tag = plan[index]
            next_index = (index + 1) % len(plan)
            rows = []
            tag_failed = False
            filename = out / f'{tag}_collector_{stamp}.jsonl'
            rate, peer, oid = 0, InputPeerEmpty(), 0
            names = catalog_names(args.root / 'data' / 'db.sqlite')
            if collecting and names is None:
                print('STOP: catalog unavailable')
                break
            if names is not None:
                names = names | reported_names
            for page in range(1, args.pages + 1):
                if collecting and (calls >= args.max_calls or not daily_calls_left(state, datetime.now(UTC).date(), args.daily_cap)):
                    break
                if calls:
                    await asyncio.sleep(random.uniform(20, 40))
                elif state.get('last_call_at'):
                    last_call = datetime.fromisoformat(state['last_call_at'])
                    if last_call.tzinfo is None:
                        last_call = last_call.replace(tzinfo=UTC)
                    remaining = random.uniform(20, 40) - (datetime.now(UTC) - last_call).total_seconds()
                    if remaining > 0:
                        await asyncio.sleep(remaining)
                response = None
                error = None
                try:
                    response = await client(SearchPostsRequest(offset_rate=rate, offset_peer=peer,
                                                               offset_id=oid, limit=50, hashtag=tag))
                except FloodWaitError as exc:
                    error = exc
                    tag_failed = True
                    print(f'STOP: FloodWait {exc.seconds}s')
                    stop = True
                    state['flood_until'] = (datetime.now(UTC) + timedelta(seconds=exc.seconds)).isoformat()
                except RPCError as exc:
                    error = exc
                    tag_failed = True
                    print(f'WARN: @{tag}: {exc}')
                finally:
                    calls += 1
                    state['last_call_at'] = datetime.now(UTC).isoformat()
                    if collecting:
                        today = datetime.now(UTC).date().isoformat()
                        if state.get('date') != today:
                            state['date'], state['calls'] = today, 0
                        state['calls'] += 1
                    save_state(state_path, state)
                if response is not None:
                    page_rows = post_rows(response.messages, response.chats)
                    for row in page_rows:
                        row['page'] = page
                    with filename.open('a', encoding='utf-8') as output:
                        for row in page_rows:
                            output.write(json.dumps(row, ensure_ascii=False) + '\n')
                    rows.extend(page_rows)
                if stop:
                    break
                try:
                    remains = (await client(CheckSearchPostsFloodRequest())).remains
                    if remains is None or remains < previous:
                        raise ValueError(f'remains dropped or missing: {previous} -> {remains}')
                    previous = remains
                except FloodWaitError as exc:
                    state['flood_until'] = (datetime.now(UTC) + timedelta(seconds=exc.seconds)).isoformat()
                    save_state(state_path, state)
                    print(f'STOP: FloodWait {exc.seconds}s during quota check')
                    stop = True
                    break
                except Exception as exc:
                    print(f'STOP: quota check failed: {exc}')
                    stop = True
                    break
                if error or not response.messages or not getattr(response, 'next_rate', None):
                    break
                last = response.messages[-1]
                chats = {chat.id: chat for chat in response.chats}
                chat = chats.get(getattr(last.peer_id, 'channel_id', None))
                if chat is None or getattr(chat, 'access_hash', None) is None:
                    print('WARN: last post has no peer access hash; stopping pagination')
                    break
                rate, peer, oid = response.next_rate, InputPeerChannel(chat.id, chat.access_hash), last.id
            result = tag_result(rows, direction, None if tag_failed or stop else names)
            candidates = result.pop('candidates')
            if candidates is not None:
                reported_names.update(candidate['username'] for candidate in candidates)
            result.update(direction=direction, tag=tag, verdict=verdict(result, getattr(args, 'min_new', 1)))
            results.append(result)
            print(f'{direction} #{tag}: {result}')
            if collecting and not stop and not args.dry_run and candidates:
                if db is None:
                    db = open_catalog(args.root / 'data' / 'db.sqlite')
                for candidate in candidates:
                    outcome = await insert_candidate(db, candidate, direction)
                    if outcome == 'inserted':
                        counts[direction] += 1
                    elif outcome == 'locked':
                        print('STOP: database lock retries exhausted')
                        stop = True
                        break
            if collecting and not stop:
                state['next_index'] = next_index
                save_state(state_path, state)
            index = next_index
    finally:
        if db is not None:
            db.conn.close()
        if not collecting:
            (out / f'collector_validate_{stamp}.json').write_text(
                json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
        print(f'calls: {calls}; inserted: {dict(counts)}')


def load_similar_state(path):
    if not path.exists():
        return {'date': '', 'resolves': 0, 'flood_until': None, 'done': {}}
    with path.open(encoding='utf-8') as source:
        state = json.load(source)
    if (not isinstance(state, dict) or not isinstance(state.get('resolves'), int)
            or state['resolves'] < 0 or not isinstance(state.get('done'), dict)):
        raise ValueError('invalid similar state')
    return state


async def run_similar(args, client, plan, state, state_path, report):
    from telethon.errors import FloodWaitError, RPCError
    from telethon.tl.functions.channels import GetChannelRecommendationsRequest

    db = None
    resolves = recommended = inserted = 0
    stopped = False

    def record(seed, status, error=None, channels=None):
        channels = channels or []
        report.write(json.dumps({'seed': seed, 'status': status, 'error': error,
                                 'recommended': len(channels), 'channels': channels}, ensure_ascii=False) + '\n')
        report.flush()

    try:
        names = catalog_names(args.root / 'data' / 'db.sqlite') if client else set()
        if names is None:
            print('STOP: catalog unavailable')
            return
        for seed, action, detail in plan:
            if client is None or stopped or action != 'run':
                reason = (detail if action == 'done' else 'stopped' if stopped else
                          'flood' if client is None and flood_blocked(state, datetime.now(UTC)) else 'cap')
                record(seed, 'skip', reason)
                if action == 'done':
                    print(f'skip @{seed}: done {detail}')
                continue
            if resolves:
                await asyncio.sleep(random.uniform(*args.delay))
            state = rollover_similar_state(state, datetime.now(UTC).date())
            if state['resolves'] >= args.daily_cap:
                record(seed, 'skip', 'cap')
                continue
            # Reserve the resolve before the network call so a crash cannot bypass the cap.
            state['resolves'] += 1
            resolves += 1
            save_state(state_path, state)
            try:
                entity = await client.get_entity(seed)
                if not (getattr(entity, 'broadcast', False) or getattr(entity, 'megagroup', False)):
                    record(seed, 'error', 'not a channel')
                    print(f'WARN: @{seed}: not a channel')
                    continue
                response = await client(GetChannelRecommendationsRequest(channel=entity))
                candidates = similar_candidates(response.chats, seed, names)
                channels = []
                for candidate in candidates:
                    if db is None:
                        db = open_catalog(args.root / 'data' / 'db.sqlite')
                    outcome = await insert_candidate(db, candidate, source='tg_similar2')
                    if outcome == 'locked':
                        raise OSError('database lock retries exhausted')
                    is_new = outcome == 'inserted'
                    inserted += is_new
                    names.add(candidate['username'])
                    channels.append({key: candidate[key] for key in ('username', 'title', 'subscribers')} | {'new': is_new})
                recommended += len(channels)
                record(seed, 'ok', channels=channels)
                state['done'][seed] = datetime.now(UTC).isoformat()
                save_state(state_path, state)
                print(f'@{seed}: recommended {len(channels)}')
            except FloodWaitError as exc:
                state['flood_until'] = (datetime.now(UTC) + timedelta(seconds=exc.seconds)).isoformat()
                save_state(state_path, state)
                record(seed, 'flood', str(exc))
                print(f'STOP: FloodWait {exc.seconds}s at @{seed}')
                stopped = True
            except (RPCError, ValueError, TypeError, ConnectionError, OSError) as exc:
                record(seed, 'error', f'{type(exc).__name__}: {exc}')
                print(f'WARN: @{seed}: {type(exc).__name__}: {exc}')
                if isinstance(exc, (ConnectionError, OSError)):
                    stopped = True
    finally:
        if db is not None:
            db.conn.close()
        if client is None and flood_blocked(state, datetime.now(UTC)):
            print(f'STOP: FloodWait until {state["flood_until"]}')
        print(f'similar: seeds {len(plan)}, resolves {resolves}, recommended {recommended}, inserted {inserted}')


async def main_async(args, plan, similar_state=None, state_path=None, report=None):
    from telethon import TelegramClient
    settings = Settings(_env_file=args.root / '.env')
    client = TelegramClient(session_path(args.session, args.root), settings.tg_api_id, settings.tg_api_hash,
                            flood_sleep_threshold=0, receive_updates=False)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise SystemExit('Session is not authorized')
        if args.cmd == 'similar':
            await run_similar(args, client, plan, similar_state, state_path, report)
        else:
            await run(args, client, plan)
    finally:
        await client.disconnect()


def stale_lock_reason(path):
    """Use lock timestamp, or mtime for malformed locks, without platform PID probes."""
    try:
        parts = path.read_text(encoding='utf-8').split()
        if len(parts) != 2 or int(parts[0]) <= 0:
            raise ValueError('invalid lock')
        created = datetime.fromisoformat(parts[1])
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        reason = 'timestamp older than 6 hours'
    except (ValueError, UnicodeError):
        created = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        reason = 'unparseable lock older than 6 hours'
    return reason if datetime.now(UTC) - created > timedelta(hours=6) else None


def run_similar_cli(args, seeds, out, state_path):
    out.mkdir(parents=True, exist_ok=True)
    lock_path = out / 'similar.lock'
    for attempt in range(2):
        try:
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                reason = stale_lock_reason(lock_path) if attempt == 0 else None
                if reason:
                    print(f'WARN: removing stale lock {lock_path} ({reason})')
                    lock_path.unlink()
                    continue
            except FileNotFoundError:
                if attempt == 0:
                    continue
            print(f'STOP: another similar run holds {lock_path} (remove it if stale)')
            return
    try:
        with os.fdopen(lock_fd, 'w', encoding='utf-8') as lock:
            lock.write(f'{os.getpid()} {datetime.now(UTC).isoformat()}\n')
        now = datetime.now(UTC)
        state = rollover_similar_state(load_similar_state(state_path), now.date())
        plan = select_similar_seeds(seeds, state, now, args.max_seeds, args.daily_cap)
        blocked = flood_blocked(state, now)
        stamp = now.strftime('%Y%m%d_%H%M%S_%f')
        with (out / f'similar_{stamp}.jsonl').open('w', encoding='utf-8') as report:
            if blocked or not any(action == 'run' for _, action, _ in plan):
                asyncio.run(run_similar(args, None, plan, state, state_path, report))
            else:
                asyncio.run(main_async(args, plan, state, state_path, report))
    finally:
        lock_path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--session', required=True)
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--tags', type=Path, default=ROOT / 'config' / 'catalog_collector_tags.yaml')
    parser.add_argument('--directions')
    sub = parser.add_subparsers(dest='cmd', required=True)
    validate = sub.add_parser('validate')
    validate.add_argument('--pages', type=int, default=2)
    validate.add_argument('--min-new', type=int, default=1)
    collect = sub.add_parser('collect')
    collect.add_argument('--pages', type=int, default=3)
    collect.add_argument('--max-calls', type=int, default=100)
    collect.add_argument('--daily-cap', type=int, default=300)
    collect.add_argument('--dry-run', action='store_true')
    similar = sub.add_parser('similar')
    similar.add_argument('--seeds', default='')
    similar.add_argument('--seed-file', type=Path)
    similar.add_argument('--max-seeds', type=int, default=8)
    similar.add_argument('--daily-cap', type=int, default=20)
    similar.add_argument('--delay', default='20,40')
    similar.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    args.root = args.root.resolve()
    try:
        session_path(args.session, args.root)
        if args.cmd == 'similar':
            seeds = parse_seeds(args.seeds, args.seed_file.read_text(encoding='utf-8') if args.seed_file else '')
            if not seeds:
                raise ValueError('at least one seed is required')
            args.delay = tuple(float(x) for x in args.delay.split(','))
            if (len(args.delay) != 2 or not 1 <= args.delay[0] <= args.delay[1]
                    or not all(math.isfinite(x) for x in args.delay)
                    or args.max_seeds < 1 or args.daily_cap < 1):
                raise ValueError('invalid similar limits or delay')
            out = args.root / 'data' / 'tg_hashtag_pool'
            state_path = out / 'similar_state.json'
            if args.dry_run:
                now = datetime.now(UTC)
                state = rollover_similar_state(load_similar_state(state_path), now.date())
                plan = select_similar_seeds(seeds, state, now, args.max_seeds, args.daily_cap)
                blocked = flood_blocked(state, now)
                print(f'caps: max seeds {args.max_seeds}, daily {state["resolves"]}/{args.daily_cap}; flood_until: {state["flood_until"]}')
                for seed, action, detail in plan:
                    print(f'@{seed}: {"skip flood" if blocked else action} {detail or ""}'.rstrip())
                return
        else:
            with args.tags.open(encoding='utf-8') as source:
                tags = load_tag_map(yaml.safe_load(source))
            plan = tag_plan(tags, args.directions.split(',') if args.directions else None)
            if args.pages < 1 or (args.cmd == 'collect' and (args.max_calls < 1 or args.daily_cap < 1)) or (args.cmd == 'validate' and args.min_new < 1):
                raise ValueError('limits must be positive')
    except (ValueError, OSError, yaml.YAMLError) as exc:
        parser.error(str(exc))
    if args.cmd == 'similar':
        try:
            run_similar_cli(args, seeds, out, state_path)
        except OSError as exc:
            print(f'STOP: network: {exc}')
            raise SystemExit(1) from exc
    else:
        asyncio.run(main_async(args, plan))


if __name__ == '__main__':
    main()

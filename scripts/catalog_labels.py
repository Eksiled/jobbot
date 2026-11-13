"""Label candidate catalog sources using pool posts and DeepSeek."""
from __future__ import annotations

import argparse
import json
import logging
import random
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.catalog_labels import build_prompt, liveness, parse_labels, resolve_kind, summarize  # noqa: E402
from core.config import DB_PATH, Settings, load_app  # noqa: E402
from core.db import DB, cache_key, connect_readonly  # noqa: E402
from core.privacy import private_values  # noqa: E402
from core.text_gen import TextGen  # noqa: E402
from scripts.catalog_build import POOL_GLOB, collect_from_pools  # noqa: E402

log = logging.getLogger(__name__)
MODEL = "deepseek-chat"
CACHE_KIND = "catalog_labels_v1"


def make_llm():
    key = Settings().deepseek_api_key
    if not key:
        raise ValueError("DeepSeek API key is missing")
    app = load_app()
    llm = TextGen(provider="deepseek", generation_model=MODEL, relevance_model=MODEL,
                  api_key=key, db=None)
    llm.client = llm.client.with_options(max_retries=0)
    llm.set_private_values(private_values([app.profile, *app.profiles.values()]))
    return llm


def _backup(path: str) -> Path:
    source_path = Path(path)
    folder = source_path.parent / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"db.sqlite.{datetime.now():%Y%m%d-%H%M%S}.pre_catalog_labels"
    created = False
    try:
        with target.open("xb"):
            created = True
        with closing(connect_readonly(source_path)) as source, closing(sqlite3.connect(target)) as dest:
            source.backup(dest)
    except Exception:
        if created:
            target.unlink(missing_ok=True)
        raise
    return target


class _Calls:
    def __init__(self, llm, cap):
        self.llm = llm
        self.cap = cap
        self.count = 0
        self.cap_reached = False
        self.lock = threading.Lock()
        self.stop = threading.Event()

    def run(self, username, prompt):
        invalid = 0
        failures = 0
        while True:
            with self.lock:
                if self.stop.is_set():
                    return "stopped", None
                if self.count >= self.cap:
                    if not self.cap_reached:
                        log.warning("LLM call cap reached (%s)", self.cap)
                    self.cap_reached = True
                    return "cap", None
                self.count += 1
            try:
                answer = self.llm._call(MODEL, prompt, max_tokens=60, temperature=0.0)
            except Exception as exc:
                failures += 1
                if failures >= 3:
                    log.warning("@%s: LLM failed: %s", username, exc)
                    return "failed", None
                if self.stop.wait(2 ** failures + random.uniform(0, 0.25)):
                    return "stopped", None
                continue
            parsed = parse_labels(answer)
            if parsed is not None:
                return "ok", parsed
            invalid += 1
            if invalid >= 2:
                return "invalid", None


def main(argv=None, *, llm_factory=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(DB_PATH))
    parser.add_argument("--pools", default=POOL_GLOB)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--llm-cap", type=int, default=4000)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--usernames")
    parser.add_argument("--report-json")
    args = parser.parse_args(argv)
    if not 1 <= args.workers <= 8 or args.llm_cap < 0 or (args.limit is not None and args.limit < 0):
        parser.error("workers must be 1..8; limit and llm-cap must be nonnegative")
    try:
        llm = (llm_factory or make_llm)()
    except Exception as exc:
        log.error("Cannot initialize DeepSeek: %s", exc)
        return 2
    pools = collect_from_pools(args.pools)
    try:
        if args.apply:
            _backup(args.db)
            db = DB(args.db)
            conn = db.conn
        else:
            db = None
            conn = connect_readonly(args.db)
    except Exception as exc:
        log.error("Cannot prepare database or backup: %s", exc)
        return 2
    try:
        rows = conn.execute("SELECT username, title, peer_type, last_post_ts FROM channel_catalog "
                            "WHERE status='candidate' ORDER BY quality_score DESC, username").fetchall()
        if args.usernames is not None:
            selected = {name.strip().lstrip('@').lower() for name in args.usernames.split(',')}
            rows = [row for row in rows if row['username'] in selected]
        if args.limit is not None:
            rows = rows[:args.limit]
        now = datetime.now(UTC)
        report = []
        pending = []
        stats = dict(eligible=len(rows), labelled=0, no_posts=0, cache_hits=0,
                     api_calls=0, llm_failed=0, llm_invalid=0, llm_skipped_cap=0,
                     cap_reached=False)
        calls = _Calls(llm, args.llm_cap)
        batch = []

        def finish(label):
            report.append(label)
            if db is not None:
                batch.append(label)
                if len(batch) >= 50:
                    db.set_catalog_labels(batch)
                    batch.clear()

        executor = ThreadPoolExecutor(max_workers=args.workers)
        try:
            for row in rows:
                username = row['username']
                pool = pools.get(username, {})
                label = dict(username=username, title=row['title'], kind=None, purpose=None,
                             purpose_direction=None, liveness=liveness(
                                 pool.get('dates', []), row['last_post_ts'], now=now))
                posts = pool.get('texts', [])
                if not posts:
                    stats['no_posts'] += 1
                    finish(label)
                    continue
                prompt = build_prompt(username, row['title'], row['peer_type'], posts)
                key = cache_key(CACHE_KIND, MODEL, prompt)
                cached = db.cache_get(key) if db is not None else None
                parsed = parse_labels(cached) if cached else None
                if parsed is not None:
                    stats['cache_hits'] += 1
                    label.update(kind=resolve_kind(parsed['kind'], row['peer_type'], username),
                                 purpose=parsed['purpose'], purpose_direction=parsed['direction'])
                    stats['labelled'] += 1
                    finish(label)
                else:
                    pending.append((executor.submit(calls.run, username, prompt), label, key, row['peer_type']))
            futures = {future: (label, key, peer) for future, label, key, peer in pending}
            for future in as_completed(futures):
                label, key, peer = futures[future]
                outcome, parsed = future.result()
                if outcome == 'ok':
                    if db is not None:
                        db.cache_set(key, CACHE_KIND, json.dumps(parsed))
                    label.update(kind=resolve_kind(parsed['kind'], peer, label['username']),
                                 purpose=parsed['purpose'], purpose_direction=parsed['direction'])
                    stats['labelled'] += 1
                elif outcome in ('failed', 'invalid'):
                    stats['llm_' + outcome] += 1
                elif outcome == 'cap':
                    stats['llm_skipped_cap'] += 1
                finish(label)
        except BaseException:
            calls.stop.set()
            executor.shutdown(wait=True, cancel_futures=True)
            raise
        else:
            executor.shutdown(wait=True)
        if batch:
            db.set_catalog_labels(batch)
        stats['api_calls'] = calls.count
        stats['cap_reached'] = calls.cap_reached
        summary = summarize(report)
        print(json.dumps({'totals': stats, 'summary': summary}, ensure_ascii=False, default=str))
        if args.limit is not None:
            for label in report:
                print("@{username} | {title} | {kind} | {purpose} | {purpose_direction} | {liveness}".format(**label))
        if args.report_json:
            Path(args.report_json).write_text(json.dumps(
                {'totals': stats, 'summary': summary, 'labels': report}, ensure_ascii=False,
                indent=2, default=str), encoding='utf-8')
        return 0
    finally:
        if db is not None:
            db.close()
        else:
            conn.close()


if __name__ == '__main__':
    sys.exit(main())

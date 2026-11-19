"""Smoke the LinkedIn queue on a database copy with a fake 429 source."""
import asyncio
import logging
import sqlite3
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = '#273'


def check_273(install) -> list:
    from scripts import smoke_live_checks as s

    if install is None:
        return [s.skip(SECTION, 'очередь', 'конфиг установки не загрузился')]
    path = Path(install.root) / 'data' / 'db.sqlite'
    if not path.is_file():
        return [s.skip(SECTION, 'очередь', 'базы нет')]

    from core.db import DB
    from core.timeutils import tz_of
    from part_linkedin import runner
    from part_linkedin.logic import backoff_hours_for, is_stale_pending, last_pass_due
    from part_linkedin.source import LinkedInMarkupChanged, LinkedInUnavailable

    class Source:
        def __init__(self):
            self.search_calls = []
            self.detail_calls = []

        async def search(self, *args):
            self.search_calls.append(args)
            raise LinkedInUnavailable('HTTP 429')

        async def fetch_detail(self, ident):
            self.detail_calls.append(ident)
            raise LinkedInUnavailable('HTTP 429')

    class Notifier:
        def __init__(self):
            self.calls = []

        async def send(self, *args, **kwargs):
            self.calls.append((args, kwargs))

    with tempfile.TemporaryDirectory() as tmp:
        copy_path = Path(tmp) / 'db.sqlite'
        src = sqlite3.connect(f'file:{path.as_posix()}?mode=ro', uri=True)
        try:
            dst = sqlite3.connect(copy_path)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        db = DB(copy_path)
        try:
            if not db.conn.execute('SELECT 1 FROM linkedin_vacancies LIMIT 1').fetchone():
                return [s.skip(SECTION, 'очередь', 'нет вакансий LinkedIn')]
            cfg = install.cfg.model_copy(update={
                'linkedin': install.cfg.linkedin.model_copy(update={'request_pause': [0, 0]}),
            })
            li = cfg.linkedin
            profiles = install.profiles
            profile = next(iter(profiles.values()), getattr(install, 'profile', None))
            ctx = SimpleNamespace(app=SimpleNamespace(cfg=cfg, profiles=profiles, profile=profile),
                                  db=db, log=logging.getLogger('smoke273'), textgen=object(),
                                  notifier=Notifier())
            source = Source()
            db.set_meta('linkedin_backoff_until', '')
            db.set_meta('linkedin_backoff_streak', '0')
            last_pass = db.get_meta('linkedin_last_pass_at')
            now = datetime.now(UTC)
            rows = db.linkedin_pending_ages()
            predicted = sum(is_stale_pending(row['posted_at'], row['created_at'], now,
                                             li.pending_stale_days, tz_of(install.cfg)) for row in rows)
            pending_before_work = len(rows) - predicted
            attempts = {row['linkedin_id']: row['attempts'] for row in db.conn.execute(
                "SELECT linkedin_id, attempts FROM linkedin_vacancies WHERE status='pending'")}
            counts = asyncio.run(runner.run_linkedin_pass(ctx, source))
            remaining_stale = sum(is_stale_pending(row['posted_at'], row['created_at'], now,
                                                   li.pending_stale_days, tz_of(install.cfg))
                                  for row in db.linkedin_pending_ages())
            results = []
            good = counts['stale'] == predicted and remaining_stale == 0
            results.append((s.ok if good else s.fail)(SECTION, 'устаревание',
                           f"ожидалось {predicted}, обработано {counts['stale']}, осталось {remaining_stale}"))
            overloaded = pending_before_work > li.max_pending
            good = (not source.search_calls and counts['search_skipped'] == 1 if overloaded
                    else bool(source.search_calls) and counts['result'] == 'unavailable')
            results.append((s.ok if good else s.fail)(SECTION, 'обратное давление',
                           f"pending={pending_before_work}, лимит={li.max_pending}; "
                           + ('поиск пропущен' if overloaded else 'поиск вызван')))
            if source.detail_calls:
                ident = source.detail_calls[0]
                row = db.linkedin_get(ident)
                newest = db.conn.execute("SELECT MAX(created_at) FROM linkedin_vacancies WHERE status='pending'").fetchone()[0]
                good = (row is not None and row['status'] == 'pending' and row['attempts'] == attempts[ident]
                        and row['created_at'] == newest)
                results.append((s.ok if good else s.fail)(SECTION, 'свежие первыми', f'id={ident}'))
            else:
                results.append(s.skip(SECTION, 'свежие первыми', 'детали не запрашивались'))

            pauses_ok = True
            pass_results = []
            pass_times = []
            for streak in range(1, 4):
                if streak > 1:
                    db.set_meta('linkedin_backoff_until', '')
                    counts = asyncio.run(runner.run_linkedin_pass(ctx, source))
                pass_results.append(counts['result'])
                pass_times.append(db.get_meta('linkedin_last_pass_at'))
                try:
                    until = datetime.fromisoformat(db.get_meta('linkedin_backoff_until'))
                    expected = datetime.now(UTC) + timedelta(hours=backoff_hours_for(streak, li.backoff_steps_hours))
                    valid_time = abs((until - expected).total_seconds()) <= 300
                except (TypeError, ValueError):
                    valid_time = False
                pauses_ok &= (counts['result'] == 'unavailable'
                              and db.get_meta('linkedin_backoff_streak') == str(streak) and valid_time)
            results.append((s.ok if pauses_ok else s.fail)(SECTION, 'пауза растёт',
                           f"результаты проходов: {', '.join(pass_results)}"))
            now = datetime.now(UTC)
            state, due = last_pass_due((now - timedelta(hours=li.interval_hours / 2)).isoformat(), now, li.interval_hours)
            good = (all(result == 'unavailable' for result in pass_results)
                    and all(value == last_pass for value in pass_times)
                    and state == 'ok' and due > 0 and last_pass_due(None, now, li.interval_hours) == ('absent', 0))
            results.append((s.ok if good else s.fail)(SECTION, 'время прохода', f'до следующего: {due} с'))
            future_state, future_due = last_pass_due('2099-01-01T00:00:00Z', now, li.interval_hours)
            results.append((s.ok if future_state == 'future' and future_due == li.interval_hours * 3600 else s.fail)(
                SECTION, 'будущее время', f'задержка: {future_due} с'))

            class MarkupSource(Source):
                async def search(self, *args):
                    raise LinkedInMarkupChanged('unexpected search response')

            li.max_pending = db.linkedin_count('pending') + 1
            li.queries = ['smoke']
            li.locations = ['Worldwide']
            db.set_meta('linkedin_backoff_until', '')
            streak_before = db.get_meta('linkedin_backoff_streak')
            markup_counts = asyncio.run(runner.run_linkedin_pass(ctx, MarkupSource()))
            good = (markup_counts['result'] == 'unavailable'
                    and db.get_meta('linkedin_backoff_streak') == streak_before)
            results.append((s.ok if good else s.fail)(SECTION, 'ошибка вёрстки',
                           f'серия ограничений: {streak_before}'))
            return results
        finally:
            db.close()


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    from scripts import smoke_live_checks as live

    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent
    for res in check_273(live.load_install(root)):
        print(res.line())

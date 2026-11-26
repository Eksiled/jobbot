"""Smoke the ATS migration and feeds without writing to the installation."""
import asyncio
import logging
import math
import os
import random
import sqlite3
import tempfile
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from scripts.smoke_live_checks import Result

SECTION = '#102'
TABLES = ('tg_vacancies', 'hh_applications', 'habr_vacancies', 'linkedin_vacancies')


def _counts(conn):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {name: conn.execute(f'SELECT COUNT(*) FROM {name}').fetchone()[0]
            for name in TABLES if name in tables}


def _offline(db, install):
    from core.remote_geo import country_resolver
    from part_ats import runner
    from part_ats.logic import location_verdict, parse_himalayas, parse_jobicy, title_gate
    from part_linkedin.logic import profile_country_set
    from scripts import smoke_live_checks as s

    profiles = install.profiles
    profile = next((p for p in profiles.values() if p.filter_keywords), None)
    if profile is None:
        return s.skip(SECTION, 'офлайн-проход', 'нет профиля с ключевыми словами')
    cfg = install.cfg.model_copy(deep=True)
    cfg.ats.enabled = True
    allowed, resolver = profile_country_set(profiles, cfg), country_resolver(cfg)
    country = next((name for name, canonical in resolver.items() if canonical not in allowed
                    and location_verdict((name,), allowed, resolver, cfg.ats.region_aliases,
                                         cfg.ats.anywhere_words, cfg) is False), None)
    if country is None:
        return s.skip(SECTION, 'офлайн-проход', 'нет страны вне стран профилей')
    title = profile.filter_keywords[0]
    filter_cfg = cfg.tg_monitor.filter
    candidates = (f'Zzqx Operator {uuid4().hex}' for _ in range(10))
    other = next((candidate for candidate in candidates
                  if not title_gate(candidate, profiles, filter_cfg.stop_words, filter_cfg.negation)), None)
    if other is None:
        return s.skip(SECTION, 'офлайн-проход', 'не найдено название без ключевых слов')
    token = uuid4().hex
    company = 'Smoke ' + token
    description = 'A remote position with a talented team building useful products together'
    common = dict(companyName=company, description=description, applicationLink='https://example.org/job')
    himalayas = parse_himalayas({'jobs': [
        dict(common, guid=token + 'a', title=title, locationRestrictions=[]),
        dict(common, guid=token + 'b', title=title, locationRestrictions=[country]),
        dict(common, guid=token + 'c', title=other, locationRestrictions=[]),
    ]})
    jobicy = parse_jobicy({'jobs': [dict(id=token + 'd', jobTitle=title, companyName=company,
                                        jobDescription=description, url='https://example.org/job')]})

    class Source:
        def __init__(self, name, vacancies):
            self.name, self.vacancies = name, vacancies

        def fetch(self, queries):
            return self.vacancies

    class Notifier:
        def __init__(self):
            self.texts = []

        async def send(self, text, **kwargs):
            self.texts.append(text)

    # Old queue entries and feed throttles belong to the copied installation, not this scenario.
    db.conn.execute('DELETE FROM board_vacancies')
    db.conn.execute("DELETE FROM kv WHERE key LIKE 'ats_backoff_%' OR key = 'ats_last_fetch:jobicy'")
    db.conn.commit()
    notifier = Notifier()
    ctx = SimpleNamespace(db=db, app=SimpleNamespace(cfg=cfg, profiles=profiles, profile=profile),
                          notifier=notifier, log=logging.getLogger('smoke102'),
                          textgen=SimpleNamespace(analyze_vacancy=lambda *args: {'score': 100, 'reason': 'ok'}))
    with patch.object(runner, 'make_sources', return_value=[Source('himalayas', himalayas), Source('jobicy', jobicy)]):
        asyncio.run(runner.run_ats_pass(ctx))
    rows = {row['ext_id']: (row['status'], row['reason'], row['delivered_at'])
            for row in db.conn.execute('SELECT ext_id, status, reason, delivered_at FROM board_vacancies')}
    a, b, c, d = (rows.get(token + suffix) for suffix in 'abcd')
    good = (a is not None and a[0] == 'matched' and a[2] is not None
            and b is not None and b[:2] == ('filtered', 'geo')
            and c is not None and c[:2] == ('filtered', 'title')
            and d is not None and d[0] == 'duplicate'
            and len(notifier.texts) == 1 and 'Источник: Himalayas' in notifier.texts[0])
    return (s.ok if good else s.fail)(SECTION, 'офлайн-проход',
                                      f'без ограничений={a}; гео={b}; название={c}; дубль={d}; карточек={len(notifier.texts)}')


def _live(install, db_path):
    from core.remote_geo import country_resolver
    from part_ats.logic import location_verdict, title_gate
    from part_ats.sources import BoardUnavailable, get_json
    from part_ats.sources.himalayas import HimalayasSource
    from part_ats.sources.jobicy import JobicySource
    from part_linkedin.logic import default_queries, last_pass_due, profile_country_set
    from scripts import smoke_live_checks as s

    if os.environ.get('JOBBOT_SMOKE_ATS') != '1':
        return [s.skip(SECTION, 'сеть', 'сеть — только с JOBBOT_SMOKE_ATS=1')]
    cfg = install.cfg.model_copy(deep=True)
    cfg.ats.himalayas_max_pages = cfg.ats.jobicy_max_pages = 1
    queries = default_queries(install.profiles)
    results = []
    allowed, resolver = profile_country_set(install.profiles, cfg), country_resolver(cfg)

    def fetch(name, source, query):
        try:
            vacancies = source.fetch(query)
        except BoardUnavailable as exc:
            return s.fail(SECTION, name, str(exc))
        counts = {True: 0, None: 0, False: 0}
        titles, examples = 0, []
        for vacancy in vacancies:
            passes = bool(title_gate(vacancy.title, install.profiles, cfg.tg_monitor.filter.stop_words,
                                     cfg.tg_monitor.filter.negation))
            verdict = location_verdict(vacancy.locations, allowed, resolver, cfg.ats.region_aliases,
                                       cfg.ats.anywhere_words, cfg)
            counts[verdict] += 1
            titles += passes
            if passes and verdict is True and len(examples) < 5:
                examples.append(f'{vacancy.title} | {vacancy.company} | {", ".join(vacancy.locations)}')
        return s.ok(SECTION, name, f'получено={len(vacancies)}, названий={titles}, '
                    f'гео True/None/False={counts[True]}/{counts[None]}/{counts[False]}; '
                    + '; '.join(examples))

    if queries:
        results.append(fetch('Himalayas', HimalayasSource(cfg.ats, request=get_json), [queries[0]]))
    else:
        results.append(s.skip(SECTION, 'Himalayas', 'нет поискового запроса'))
    with closing(s.open_ro(db_path)) as conn:
        try:
            row = conn.execute("SELECT value FROM kv WHERE key='ats_last_fetch:jobicy'").fetchone()
        except sqlite3.OperationalError as exc:
            return results + [s.skip(SECTION, 'Jobicy', f'не удалось прочитать время запроса: {exc}')]
    stamp = Path(tempfile.gettempdir()) / 'jobbot_smoke_102_jobicy.txt'
    try:
        smoke_time = stamp.read_text(encoding='utf-8') if stamp.exists() else None
    except (OSError, UnicodeError):
        return results + [s.skip(SECTION, 'Jobicy', 'не удалось прочитать время smoke')]
    for raw in (row[0] if row else None, smoke_time):
        state, remaining = last_pass_due(raw, datetime.now(UTC), 65 / 60)
        if state in ('invalid', 'future') or remaining > 0 or raw == '':
            detail = f'до следующего запроса {math.ceil(remaining / 60)} мин' if remaining else 'неверное время последнего запроса'
            return results + [s.skip(SECTION, 'Jobicy', detail)]
    if queries:
        time.sleep(random.uniform(*cfg.ats.request_pause))
    try:
        stamp.write_text(datetime.now(UTC).isoformat(), encoding='utf-8')
    except OSError:
        return results + [s.skip(SECTION, 'Jobicy', 'не удалось записать время smoke')]
    results.append(fetch('Jobicy', JobicySource(cfg.ats, request=get_json), []))
    return results


def check_102(install) -> list[Result]:
    from core.db import DB
    from scripts import smoke_live_checks as s

    if install is None:
        return [s.skip(SECTION, 'копия БД', 'конфиг установки не загрузился')]
    path = Path(install.root) / 'data' / 'db.sqlite'
    if not path.is_file():
        return [s.skip(SECTION, 'копия БД', 'базы нет')]
    with tempfile.TemporaryDirectory(prefix='jobbot_smoke102_') as tmp:
        with closing(s.open_ro(path)) as src:
            copy, reason = s.copy_db_with_retry(src, Path(tmp))
        if copy is None:
            return [s.skip(SECTION, 'копия БД', reason)]
        with closing(sqlite3.connect(copy)) as conn:
            before = _counts(conn)
        db = DB(copy)
        db.close()
        db = DB(copy)
        try:
            after = _counts(db.conn)
            objects = {row[0] for row in db.conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'index')")}
            good = before == {name: after.get(name) for name in before} and {
                'board_vacancies', 'ix_board_status', 'ix_board_norm_key'} <= objects
            results = [(s.ok if good else s.fail)(SECTION, 'миграция на копии', f'до={before}; после={after}; объекты={good}')]
            results.append(_offline(db, install))
        finally:
            db.close()
    return results + _live(install, path)

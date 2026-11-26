import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.config import Config, Profile
from core.db import DB
from part_ats import runner
from part_ats.sources import BoardUnavailable, BoardVacancy


class FakeSource:
    def __init__(self, name, vacancies=(), error=None):
        self.name, self.vacancies, self.error, self.calls = name, vacancies, error, 0

    def fetch(self, queries):
        self.calls += 1
        if self.error:
            raise self.error
        return self.vacancies


@pytest.fixture
def setup(tmp_path, monkeypatch):
    cfg = Config()
    cfg.ats.enabled = True
    cfg.hh.min_match_score = 50
    profile = Profile(filter_keywords=['engineer'], target_roles=['Engineer'])
    db = DB(tmp_path / 'ats.sqlite')
    app = SimpleNamespace(cfg=cfg, profiles={'a': profile}, profile=profile)
    ctx = SimpleNamespace(app=app, db=db, log=logging.getLogger('test'),
                          textgen=SimpleNamespace(analyze_vacancy=lambda *args: {'score': 90, 'reason': 'yes'}),
                          notifier=SimpleNamespace(send=AsyncMock()))
    monkeypatch.setattr(runner, 'with_v2', AsyncMock(side_effect=lambda ctx, text, scores, key, **kw: scores))
    yield ctx
    db.close()


def vacancy(source, ident, title='Engineer', locations=(), posted_at=None):
    return BoardVacancy(source, ident, title, 'Example', locations, 'https://example.org/job',
                        posted_at, None, 'A remote position with a talented team building useful products together')


def test_disabled_and_filters(setup, monkeypatch):
    ctx = setup
    old = (datetime.now(UTC) - timedelta(days=90)).isoformat()
    source = FakeSource('himalayas', [vacancy('himalayas', '1', posted_at=old),
                                     vacancy('himalayas', '2', title='Designer'),
                                     vacancy('himalayas', '3', locations=('USA',))])
    monkeypatch.setattr(runner, 'make_sources', lambda cfg: [source])
    monkeypatch.setattr(runner, 'profile_country_set', lambda *args: {'poland'})
    ctx.app.cfg.ats.enabled = False
    asyncio.run(runner.run_ats_pass(ctx))
    assert source.calls == 0
    ctx.app.cfg.ats.enabled = True
    asyncio.run(runner.run_ats_pass(ctx))
    rows = ctx.db.conn.execute('SELECT reason FROM board_vacancies ORDER BY id').fetchall()
    assert [r['reason'] for r in rows] == ['stale', 'title', 'geo']


def test_unavailable_other_source_and_jobicy_guard(setup, monkeypatch):
    ctx = setup
    broken = FakeSource('himalayas', error=BoardUnavailable('busy', 100))
    good = FakeSource('jobicy', [vacancy('jobicy', '1')])
    monkeypatch.setattr(runner, 'make_sources', lambda cfg: [broken, good])
    asyncio.run(runner.run_ats_pass(ctx))
    assert ctx.db.get_meta('ats_backoff_until:himalayas')
    assert ctx.db.ats_seen_ids('jobicy', ['1']) == {'1'}
    asyncio.run(runner.run_ats_pass(ctx))
    assert broken.calls == good.calls == 1


def test_llm_error_and_none_keep_pending(setup, monkeypatch):
    ctx = setup
    source = FakeSource('himalayas', [vacancy('himalayas', '1')])
    monkeypatch.setattr(runner, 'make_sources', lambda cfg: [source])
    ctx.textgen = None
    asyncio.run(runner.run_ats_pass(ctx))
    row = ctx.db.ats_pending(1)[0]
    def fail(*args):
        raise RuntimeError('unavailable')
    ctx.textgen = SimpleNamespace(analyze_vacancy=fail)
    asyncio.run(runner.run_ats_pass(ctx))
    assert ctx.db.ats_get(row['id'])['llm_errors'] == 1
    assert ctx.db.ats_get(row['id'])['status'] == 'pending'


def test_duplicate_and_threshold(setup, monkeypatch):
    ctx = setup
    first = FakeSource('himalayas', [vacancy('himalayas', '1')])
    second = FakeSource('jobicy', [vacancy('jobicy', '2')])
    monkeypatch.setattr(runner, 'make_sources', lambda cfg: [first, second])
    asyncio.run(runner.run_ats_pass(ctx))
    rows = ctx.db.conn.execute('SELECT status FROM board_vacancies ORDER BY id').fetchall()
    assert [r['status'] for r in rows] == ['matched', 'duplicate']
    assert ctx.notifier.send.await_count == 1


def test_below_threshold(setup, monkeypatch):
    ctx = setup
    ctx.textgen.analyze_vacancy = lambda *args: {'score': 10, 'reason': 'low'}
    monkeypatch.setattr(runner, 'make_sources', lambda cfg: [FakeSource('himalayas', [vacancy('himalayas', '1')])])
    asyncio.run(runner.run_ats_pass(ctx))
    assert ctx.db.ats_count('below') == 1
    assert ctx.notifier.send.await_count == 0


def test_failed_jobicy_attempt_is_hourly_limited(setup, monkeypatch):
    start = datetime.now(UTC)
    class Clock(datetime):
        current = start
        @classmethod
        def now(cls, tz=None):
            return cls.current
    monkeypatch.setattr(runner, 'datetime', Clock)
    source = FakeSource('jobicy', error=BoardUnavailable('busy', 60))
    monkeypatch.setattr(runner, 'make_sources', lambda cfg: [source])
    asyncio.run(runner.run_ats_pass(setup))
    Clock.current += timedelta(minutes=2)
    asyncio.run(runner.run_ats_pass(setup))
    assert source.calls == 1


@pytest.mark.parametrize(('company', 'description', 'expected'), [
    ('Example', 'Entirely different responsibilities for specialists working on security infrastructure systems', 'matched'),
    ('Example', 'A remote position with a talented team building useful products together', 'duplicate'),
    ('', 'A remote position with a talented team building useful products together', 'matched'),
])
def test_cross_feed_repeat_requires_full_match(setup, monkeypatch, company, description, expected):
    first, second = vacancy('himalayas', '1'), vacancy('jobicy', '2')
    first.company = second.company = company
    second.description = description
    monkeypatch.setattr(runner, 'make_sources', lambda cfg: [FakeSource('himalayas', [first]), FakeSource('jobicy', [second])])
    asyncio.run(runner.run_ats_pass(setup))
    rows = setup.db.conn.execute('SELECT status FROM board_vacancies ORDER BY id').fetchall()
    assert [row['status'] for row in rows] == ['matched', expected]
    assert setup.notifier.send.await_count == (1 if expected == 'duplicate' else 2)


@pytest.mark.parametrize(('retry', 'seconds'), [(99999999, 86400), (-1, 7200), ('garbage', 7200)])
def test_retry_after_cap_and_fallback(setup, monkeypatch, retry, seconds):
    source = FakeSource('himalayas', error=BoardUnavailable('busy', retry))
    monkeypatch.setattr(runner, 'make_sources', lambda cfg: [source])
    before = datetime.now(UTC)
    asyncio.run(runner.run_ats_pass(setup))
    until = datetime.fromisoformat(setup.db.get_meta('ats_backoff_until:himalayas'))
    assert seconds <= (until - before).total_seconds() < seconds + 5


@pytest.mark.parametrize('reason', ['format', 'geo_text'])
def test_pending_filter_records_reason(setup, monkeypatch, reason):
    source = FakeSource('company', [vacancy('company', '1')])
    monkeypatch.setattr(runner, 'make_sources', lambda cfg: [source])
    if reason == 'format':
        monkeypatch.setattr(runner, 'office_format', lambda text: 'office')
        monkeypatch.setattr(runner, 'format_accepting_profiles', lambda profiles, cut: {})
    else:
        monkeypatch.setattr(runner, 'geo_eligible_profiles', lambda *args, **kwargs: ({}, None))
    asyncio.run(runner.run_ats_pass(setup))
    row = setup.db.conn.execute('SELECT status, reason FROM board_vacancies').fetchone()
    assert (row['status'], row['reason']) == ('filtered', reason)


@pytest.mark.parametrize('source_name', ['himalayas', 'jobicy'])
@pytest.mark.parametrize('llm_format', ['office', 'hybrid'])
def test_remote_boards_ignore_format_cuts(setup, monkeypatch, source_name, llm_format):
    vac = vacancy(source_name, '1')
    vac.description = 'A hybrid team; visit our office in London quarterly.'
    monkeypatch.setattr(runner, 'make_sources', lambda cfg: [FakeSource(source_name, [vac])])
    monkeypatch.setattr(runner, 'v2_of', lambda scores: {'work_format': llm_format, 'score': 90})
    monkeypatch.setattr(runner, 'geo_eligible_profiles', lambda profiles, *a, **kw: (profiles, None))
    asyncio.run(runner.run_ats_pass(setup))
    row = setup.db.conn.execute('SELECT status, delivered_at FROM board_vacancies').fetchone()
    assert row['status'] == 'matched' and row['delivered_at']
    assert setup.notifier.send.await_count == 1


def test_pending_title_failure_stops_before_other_gates(setup, monkeypatch):
    setup.db.ats_insert({'source': 'himalayas', 'ext_id': '1', 'title': 'Designer'}, 'pending')
    monkeypatch.setattr(runner, 'make_sources', lambda cfg: [])
    monkeypatch.setattr(runner, 'geo_eligible_profiles', lambda *a, **kw: pytest.fail('geo called'))
    asyncio.run(runner.run_ats_pass(setup))
    row = setup.db.conn.execute('SELECT status, reason FROM board_vacancies').fetchone()
    assert (row['status'], row['reason']) == ('filtered', 'title')


def test_non_remote_llm_format_reason(setup, monkeypatch):
    source = FakeSource('company', [vacancy('company', '1')])
    monkeypatch.setattr(runner, 'make_sources', lambda cfg: [source])
    monkeypatch.setattr(runner, 'v2_of', lambda scores: {'work_format': 'office'})
    monkeypatch.setattr(runner, 'office_format', lambda text, **kw: 'office' if kw else None)
    monkeypatch.setattr(runner, 'format_accepting_profiles', lambda profiles, cut: {})
    asyncio.run(runner.run_ats_pass(setup))
    row = setup.db.conn.execute('SELECT status, reason FROM board_vacancies').fetchone()
    assert (row['status'], row['reason']) == ('filtered', 'format_llm')


def test_repeat_thresholds_are_configurable(setup, monkeypatch):
    cfg = setup.app.cfg.ats
    cfg.dedup_text_words, cfg.dedup_min_words, cfg.dedup_text_overlap = 8, 9, 0.95
    monkeypatch.setattr(runner, 'make_sources', lambda cfg: [
        FakeSource('himalayas', [vacancy('himalayas', '1')]),
        FakeSource('jobicy', [vacancy('jobicy', '2')])])
    asyncio.run(runner.run_ats_pass(setup))
    assert setup.notifier.send.await_count == 2
    cfg.dedup_min_words = 8
    cfg.dedup_text_overlap = 1.0
    monkeypatch.setattr(runner, 'make_sources', lambda cfg: [FakeSource('himalayas', [vacancy('himalayas', '3')])])
    asyncio.run(runner.run_ats_pass(setup))
    assert setup.db.conn.execute("SELECT status FROM board_vacancies WHERE ext_id='3'").fetchone()['status'] == 'duplicate'


def test_repeat_overlap_configuration_reaches_comparison(setup, monkeypatch):
    cfg = setup.app.cfg.ats
    cfg.dedup_text_words, cfg.dedup_min_words, cfg.dedup_text_overlap = 9, 7, 0.95
    original = runner.is_repeat
    seen = []
    def compare(a, b, **kwargs):
        seen.append((a, b, kwargs))
        return original(a, b, **kwargs)
    monkeypatch.setattr(runner, 'is_repeat', compare)
    monkeypatch.setattr(runner, 'make_sources', lambda cfg: [
        FakeSource('himalayas', [vacancy('himalayas', '1')]),
        FakeSource('jobicy', [vacancy('jobicy', '2')])])
    asyncio.run(runner.run_ats_pass(setup))
    assert seen[0][2]['min_overlap'] == 0.95 and seen[0][2]['min_words'] == 7
    assert len(seen[0][0]['text_head'].split()) == 9


@pytest.mark.parametrize('value', ['abc', '-5'])
def test_invalid_request_counter_preserves_pending_processing(setup, monkeypatch, caplog, value):
    monkeypatch.setattr(runner, 'local_day_bounds_utc', lambda cfg: ('', '', '2026-01-01'))
    key = 'ats_requests:2026-01-01'
    setup.db.set_meta(key, value)
    setup.db.ats_insert({'source': 'himalayas', 'ext_id': '1', 'title': 'Designer'}, 'pending')

    class BudgetSource(FakeSource):
        def fetch(self, queries):
            if self.budget() or self.budget():
                self.calls += 1
            return []

    source = BudgetSource('himalayas')
    monkeypatch.setattr(runner, 'make_sources', lambda cfg: [source])
    with caplog.at_level(logging.WARNING):
        asyncio.run(runner.run_ats_pass(setup))
    assert source.calls == 0
    assert setup.db.get_meta(key) == value
    row = setup.db.conn.execute('SELECT status, reason FROM board_vacancies').fetchone()
    assert (row['status'], row['reason']) == ('filtered', 'title')
    assert [r.message for r in caplog.records].count('[ats] invalid daily request counter') == 1


def test_request_budget_resets_on_local_day(setup, monkeypatch):
    day = ['2026-01-01']
    monkeypatch.setattr(runner, 'local_day_bounds_utc', lambda cfg: ('', '', day[0]))
    setup.app.cfg.ats.max_requests_per_day = 1
    budget = runner._request_budget(setup)
    assert budget() and not budget()
    day[0] = '2026-01-02'
    assert budget() and not budget()
    assert setup.db.get_meta('ats_requests:2026-01-01') == '1'
    assert setup.db.get_meta('ats_requests:2026-01-02') == '1'


def test_ats_menu_survives_individual_count_failure(setup, monkeypatch, caplog):
    from core.settings_menu import _ats_view
    def count(status):
        if status == 'matched':
            raise RuntimeError('database unavailable')
        return 7
    monkeypatch.setattr(setup.db, 'ats_count', count)
    text, keyboard = _ats_view(setup)
    assert 'Подошли: —' in text and text.count('7') == 2
    assert keyboard.inline_keyboard and 'Could not count ATS' in caplog.text


@pytest.mark.parametrize(('hh', 'habr', 'label'), [('applied', None, 'HH'), (None, 'matched', 'Хабр')])
def test_card_names_duplicate_source(setup, monkeypatch, hh, habr, label):
    setup.db.ats_insert({'source': 'jobicy', 'ext_id': '1', 'title': 'Engineer', 'url': 'https://example.org', 'norm_key': 'key'}, 'matched')
    row = setup.db.conn.execute('SELECT * FROM board_vacancies').fetchone()
    monkeypatch.setattr(setup.db, 'hh_status_by_key', lambda key: hh)
    monkeypatch.setattr(setup.db, 'habr_status_by_key', lambda key: habr)
    assert f'{label} (статус: {hh or habr})' in runner.ats_card(setup, row)

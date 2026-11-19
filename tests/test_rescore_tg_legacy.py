"""Regression coverage for the one-off legacy Telegram rescorer."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from core.agency import AGENCY
from core.config import Config
from core.db import DB
from core.relocation import RELOC_ABROAD, RELOC_OK
from scripts import rescore_tg_legacy as rescore


@pytest.fixture
def db(tmp_path):
    path = tmp_path / 'test.sqlite'
    database = DB(path)
    database.conn.close()
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def add(db, number, **changes):
    is_test = changes.pop('is_test', False)
    cursor = db.execute(
        "INSERT INTO tg_vacancies (source_channel, message_id, text, status, is_test, created_at) "
        "VALUES (?, ?, ?, 'digested', ?, '2026-01-01')",
        ('channel', number, f'Vacancy {number}', is_test))
    vac_id = cursor.lastrowid
    if changes:
        assignments = ', '.join(f'{key}=?' for key in changes)
        db.execute(f'UPDATE tg_vacancies SET {assignments} WHERE id=?',
                   (*changes.values(), vac_id))
    db.commit()
    return vac_id


def get_row(db, vac_id):
    return db.execute('SELECT * FROM tg_vacancies WHERE id=?', (vac_id,)).fetchone()


def test_selection_filters_and_restrictions(db):
    first = add(db, 1)
    empty = add(db, 2, match_scores='')
    for number, fields in enumerate([
        {'is_test': 1}, {'status': 'new'}, {'user_feedback': 'like'},
        {'outcome': 'reject'}, {'outreach_status': 'sent'}, {'match_scores': '{}'},
    ], 3):
        add(db, number, **fields)
    allowed = [add(db, number, outreach_status=status) for number, status in
               enumerate(('pending', 'no_contact', 'needs_manual'), 20)]
    assert [row['id'] for row in rescore.select_rows(db)] == [first, empty, *allowed]
    assert [row['id'] for row in rescore.select_rows(db, limit=1, ids=[empty, first])] == [first]
    assert rescore.select_rows(db, ids=[]) == []


def test_scoring_applies_caps_penalty_and_chooses_best(monkeypatch):
    profiles = {'a': SimpleNamespace(scoring={'location_country': 'abroad'}, agency_cap=80),
                'b': SimpleNamespace(scoring={'location_country': 'home'}, agency_cap=60)}
    monkeypatch.setattr(rescore, 'agency_verdict', lambda text: AGENCY)
    monkeypatch.setattr(rescore, 'relocation_verdict',
                        lambda text, location, ready: RELOC_ABROAD if location == 'abroad' else RELOC_OK)
    monkeypatch.setattr(rescore, 'low_info_post', lambda text: True)
    scores, key, score, reason = rescore.score_row(
        'text', profiles, lambda text, profile: (90, 'reason'), 15, 70, cfg=Config())
    assert scores['a']['score'] == 65
    assert scores['b']['score'] == 60
    assert (key, score, reason) == ('a', 65, scores['a']['reason'])
    assert scores['a']['raw_score'] == 90
    scores, key, score, _ = rescore.score_row(
        'text', profiles, lambda text, profile: (90, 'reason'), 0, 50, cfg=Config())
    assert all(entry['score'] == 50 for entry in scores.values())
    assert key == 'a' and score == 50


def test_dry_run_and_apply_only_score_fields(db):
    vac_id = add(db, 1, match_score=35, match_reason='old')
    before = dict(get_row(db, vac_id))
    rows = rescore.select_rows(db)
    profile = {'default': SimpleNamespace(location='', agency_cap=None)}
    def score_fn(text, profile):
        return 90, 'new'
    result = rescore.process_rows(db, rows, profile, score_fn, 15, 50, cfg=Config())
    assert result['written'] == 0
    assert dict(get_row(db, vac_id)) == before
    result = rescore.process_rows(db, rows, profile, score_fn, 15, 50, apply=True, cfg=Config())
    after = dict(get_row(db, vac_id))
    assert result['written'] == 1
    assert {key for key in before if before[key] != after[key]} == {
        'match_score', 'match_reason', 'match_scores'}
    assert after['status'] == 'digested'
    assert json.loads(after['match_scores'])['default']['score'] == after['match_score']


def test_apply_main_preserves_other_columns_and_cache(db, tmp_path, monkeypatch):
    vac_id = add(db, 1, match_score=35, match_reason='old')
    db.execute('INSERT INTO llm_cache (key, kind, response, created_at) VALUES (?, ?, ?, ?)',
               ('existing', 'score', 'cached', '2026-01-01'))
    db.commit()
    before = dict(get_row(db, vac_id))
    cache_before = [tuple(row) for row in db.execute('SELECT * FROM llm_cache ORDER BY key')]
    profile = SimpleNamespace(location='', agency_cap=None)
    names = {'Serbia': 'Сербия'}
    app = SimpleNamespace(cfg=SimpleNamespace(models=object(),
                          general=SimpleNamespace(relocation_penalty=15),
                          onboard_form=SimpleNamespace(country_names_ru=names),
                          scoring_v2=SimpleNamespace(country_groups={"Balkans": ["Serbia"]}),
                          tg_monitor=SimpleNamespace(low_info_cap=50)),
                          profiles={'default': profile}, profile=profile)
    monkeypatch.setattr(rescore, 'DB_PATH', tmp_path / 'test.sqlite')
    monkeypatch.setattr(rescore, 'load_app', lambda: app)

    def build(models, settings, *, db, log, profiles, country_names_ru, country_groups):
        assert db is None
        assert profiles == [profile, profile]
        assert country_names_ru == names
        assert country_groups == {"Balkans": ["Serbia"]}
        return SimpleNamespace(match_score=lambda text, profile: (90, 'new'))

    monkeypatch.setattr(rescore, 'build_textgen', build)
    assert rescore.main(['--apply']) == 0
    after = dict(get_row(db, vac_id))
    assert {key for key in before if before[key] != after[key]} == {
        'match_score', 'match_reason', 'match_scores'}
    assert [tuple(row) for row in db.execute('SELECT * FROM llm_cache ORDER BY key')] == cache_before


def test_changed_row_skipped_and_scoring_failure_continues(db, caplog):
    changed = add(db, 1)
    failed = add(db, 2)
    success = add(db, 3)
    rows = rescore.select_rows(db)
    db.execute("UPDATE tg_vacancies SET user_feedback='like' WHERE id=?", (changed,))
    db.commit()
    failed_before = dict(get_row(db, failed))

    def score(text, profile):
        if 'Vacancy 2' in text:
            raise ValueError('bad response')
        return 80, 'ok'

    counts = rescore.process_rows(db, rows, {'default': SimpleNamespace(location='', agency_cap=None)},
                                  score, 15, 50, apply=True, cfg=Config())
    assert counts == {'selected': 3, 'scored': 2, 'failed': 1, 'written': 1}
    assert get_row(db, changed)['match_scores'] is None
    assert dict(get_row(db, failed)) == failed_before
    assert get_row(db, success)['match_scores'] is not None
    assert f'vacancy {failed}' in caplog.text

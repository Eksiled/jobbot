import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_scoring_v2_profiles import profiles

from core.config import Config, Profile
from core.db import DB
from part_habr import parse_habr_callback, runner


@pytest.fixture
def setup(tmp_path, monkeypatch):
    cfg = Config()
    cfg.habr.divisions = ['Рекрутер']
    cfg.habr.request_pause = [0, 0]
    cfg.habr.max_attempts = 2
    cfg.hh.min_match_score = 50
    db = DB(tmp_path / 'db.sqlite')
    textgen = SimpleNamespace(analyze_vacancy=lambda text, profile: {'score': 90, 'reason': 'yes'})
    notifier = SimpleNamespace(send=AsyncMock())
    app = SimpleNamespace(cfg=cfg, profiles={'default': object()}, profile=object())
    ctx = SimpleNamespace(app=app, db=db, textgen=textgen, notifier=notifier, log=logging.getLogger('test'))
    payload = {'list': [{'id': 1, 'title': 'Recruiter', 'remoteWork': True,
                        'company': {'title': 'Company'}, 'divisions': [{'title': 'Рекрутер'}]}],
               'meta': {'currentPage': 1, 'totalPages': 1}}
    listing = AsyncMock(return_value=payload)
    detail = AsyncMock(return_value='<script type="application/ld+json">{"@type":"JobPosting","description":"Job"}</script>')
    monkeypatch.setattr(runner.client, 'fetch_list_page', listing)
    monkeypatch.setattr(runner.client, 'fetch_vacancy_html', detail)
    monkeypatch.setattr(runner.asyncio, 'sleep', AsyncMock())
    yield ctx, listing, detail
    db.close()


def test_matched_and_already_seen(setup):
    ctx, listing, detail = setup
    result = asyncio.run(runner.run_habr_pass(ctx))
    assert result['sent'] == 1 and ctx.db.habr_get('1')['delivered_at']
    asyncio.run(runner.run_habr_pass(ctx))
    assert detail.await_count == 1


def test_single_profile_requests_remote_only(setup):
    ctx, listing, _ = setup
    ctx.app.profiles = {}
    ctx.app.profile, _ = profiles()
    listing.return_value['list'] = []
    asyncio.run(runner.run_habr_pass(ctx))
    assert listing.await_args.args[3] is True


def test_remote_hybrid_description_passes_to_analysis(setup):
    ctx, _, detail = setup
    detail.return_value = ('<script type="application/ld+json">'
                           '{"@type":"JobPosting","description":"Hybrid role"}</script>')
    counts = asyncio.run(runner.run_habr_pass(ctx))
    assert counts['office_cut'] == 0
    assert ctx.db.habr_get('1')['status'] == 'matched'


def test_non_remote_pending_hybrid_is_cut(setup):
    ctx, listing, detail = setup
    listing.return_value['list'] = []
    ctx.db.habr_insert({'habr_id': '1', 'title': 'Recruiter', 'url': 'https://example.com', 'remote': False}, 'pending')
    detail.return_value = ('<script type="application/ld+json">'
                           '{"@type":"JobPosting","description":"Hybrid role"}</script>')
    ctx.textgen.analyze_vacancy = lambda *args: pytest.fail('must not call LLM')
    counts = asyncio.run(runner.run_habr_pass(ctx))
    assert counts['office_cut'] == 1
    assert ctx.db.habr_get('1')['status'] == 'filtered'


@pytest.mark.parametrize(('preference', 'description', 'expected'), [
    ('hybrid', 'Hybrid role', True), ('hybrid', 'on-site role', False),
    ('any', 'on-site role', True),
])
def test_format_filters_profiles_before_analysis(setup, preference, description, expected):
    ctx, listing, detail = setup
    a = Profile(scoring={'format_preference': 'remote_only'})
    b = Profile(scoring={'format_preference': preference})
    ctx.app.profile, ctx.app.profiles = a, {'a': a, 'b': b}
    listing.return_value['list'] = []
    ctx.db.habr_insert({'habr_id': '1', 'title': 'Recruiter', 'url': 'https://example.com', 'remote': False}, 'pending')
    detail.return_value = ('<script type="application/ld+json">'
                           + json.dumps({'@type': 'JobPosting', 'description': description}) + '</script>')
    seen = []
    ctx.textgen.analyze_vacancy = lambda text, profile: (seen.append(profile) or {'score': 90, 'reason': 'yes'})
    asyncio.run(runner.run_habr_pass(ctx))
    assert seen == ([b] if expected else [])


def test_remote_v2_office_does_not_cut(setup, monkeypatch):
    ctx, _, _ = setup
    async def office(_ctx, _text, scores, key, **kwargs):
        return {key: {**scores[key], 'v2': {'score': 80, 'work_format': 'office'}}}
    monkeypatch.setattr(runner, 'with_v2', office)
    counts = asyncio.run(runner.run_habr_pass(ctx))
    assert counts['office_cut'] == 0
    assert ctx.db.habr_get('1')['status'] == 'matched'


def test_geo_locked_excluded_without_llm(setup):
    ctx, _, detail = setup
    profile = Profile(scoring={'location_country': 'Armenia'})
    ctx.app.profile = profile
    ctx.app.profiles = {'default': profile}
    detail.return_value = ('<script type="application/ld+json">'
                           '{"@type":"JobPosting","description":"Fully remote within the UK"}</script>')
    ctx.textgen.analyze_vacancy = lambda *args: pytest.fail('must not call LLM')
    counts = asyncio.run(runner.run_habr_pass(ctx))
    assert counts['geo_cut'] == 1
    assert ctx.db.habr_get('1')['status'] == 'filtered'


def test_required_language_below_threshold(setup):
    ctx, _, detail = setup
    profile = SimpleNamespace(languages=['Russian native', 'English C1'])
    ctx.app.profile = profile
    ctx.app.profiles = {'default': profile}
    detail.return_value = ('<script type="application/ld+json">'
                           '{"@type":"JobPosting","description":"German is required"}</script>')
    counts = asyncio.run(runner.run_habr_pass(ctx))
    assert counts['sent'] == 0
    assert ctx.db.habr_get('1')['status'] == 'below'
    assert ctx.db.habr_get('1')['best_score'] == 30


def test_llm_required_language_below_threshold(setup):
    ctx, _, detail = setup
    profile = Profile(languages=['Russian native', 'English C1'])
    ctx.app.profile = profile
    ctx.app.profiles = {'default': profile}
    detail.return_value = ('<script type="application/ld+json">'
                           '{"@type":"JobPosting","description":"Spanish speaking clients"}</script>')
    ctx.textgen.analyze_vacancy = lambda *args: {
        'score': 90, 'reason': 'yes', 'required_languages': ['es'],
    }
    counts = asyncio.run(runner.run_habr_pass(ctx))
    row = ctx.db.habr_get('1')
    assert counts['sent'] == 0 and row['status'] == 'below'
    assert row['best_score'] == 30
    assert json.loads(row['match_scores'])['default']['raw_score'] == 90


def test_llm_required_language_without_text_evidence_not_capped(setup):
    ctx, _, detail = setup
    profile = Profile(languages=['Russian native', 'English C1'])
    ctx.app.profile = profile
    ctx.app.profiles = {'default': profile}
    detail.return_value = ('<script type="application/ld+json">'
                           '{"@type":"JobPosting","description":"Working with clients"}</script>')
    ctx.textgen.analyze_vacancy = lambda *args: {
        'score': 90, 'reason': 'yes', 'required_languages': ['es'],
    }
    counts = asyncio.run(runner.run_habr_pass(ctx))
    row = ctx.db.habr_get('1')
    assert counts['sent'] == 1 and row['status'] == 'matched'
    assert row['best_score'] == 90


def test_language_cap_uses_new_winner_analysis(setup):
    ctx, _, detail = setup
    first = Profile(languages=['English C1'])
    second = Profile(languages=['German C1'])
    ctx.app.profile = first
    ctx.app.profiles = {'a': first, 'b': second}
    ctx.app.cfg.hh.min_match_score = 35
    detail.return_value = ('<script type="application/ld+json">'
                           '{"@type":"JobPosting","description":"German required"}</script>')
    ctx.textgen.analyze_vacancy = lambda text, profile: {
        'score': 90 if profile is first else 40,
        'reason': 'A' if profile is first else 'B',
        'summary': 'Summary A' if profile is first else 'Summary B',
    }
    counts = asyncio.run(runner.run_habr_pass(ctx))
    row = ctx.db.habr_get('1')
    assert counts['sent'] == 1 and row['best_key'] == 'b'
    assert json.loads(row['analysis_info'])['summary'] == 'Summary B'
    assert 'Summary B' in ctx.notifier.send.await_args.args[0]


def test_delivery_remembers_card(setup):
    ctx, _, _ = setup
    ctx.notifier.send.return_value = 123
    result = asyncio.run(runner.run_habr_pass(ctx))
    assert result['sent'] == 1
    assert ctx.db.get_meta('habr_card:1') == '123'
    ctx.db.delete_meta('habr_card:1')
    assert ctx.db.get_meta('habr_card:1') is None


def test_delivery_forgets_card_when_applied_before_remember(setup):
    ctx, _, _ = setup

    async def send(*args, **kwargs):
        assert ctx.db.habr_set_status('1', ('matched',), 'applied')
        return 123

    ctx.notifier.send.side_effect = send
    result = asyncio.run(runner.run_habr_pass(ctx))
    assert result['sent'] == 1 and result['errors'] == 0
    assert ctx.db.habr_get('1')['status'] == 'applied'
    assert ctx.db.get_meta('habr_card:1') is None


def test_remember_failure_does_not_fail_delivery(setup, monkeypatch, caplog):
    ctx, _, _ = setup
    ctx.notifier.send.return_value = 123
    def fail(*args):
        raise RuntimeError('storage failed')
    monkeypatch.setattr(ctx.db, 'set_meta', fail)
    result = asyncio.run(runner.run_habr_pass(ctx))
    assert result['sent'] == 1 and result['errors'] == 0
    assert ctx.db.habr_get('1')['delivered_at']
    assert 'карточку' in caplog.text


def test_below_gone_and_missing_description(setup):
    ctx, listing, detail = setup
    ctx.textgen.analyze_vacancy = lambda text, profile: {'score': 0, 'reason': 'no'}
    asyncio.run(runner.run_habr_pass(ctx))
    assert ctx.db.habr_get('1')['status'] == 'below'
    ctx.db.conn.execute('DELETE FROM habr_vacancies')
    ctx.db.conn.commit()
    detail.return_value = ''
    asyncio.run(runner.run_habr_pass(ctx))
    assert ctx.db.habr_get('1')['status'] == 'gone'
    ctx.db.conn.execute('DELETE FROM habr_vacancies')
    ctx.db.conn.commit()
    detail.return_value = '<html></html>'
    asyncio.run(runner.run_habr_pass(ctx))
    assert ctx.db.habr_get('1')['status'] == 'pending'
    asyncio.run(runner.run_habr_pass(ctx))
    assert ctx.db.habr_get('1')['status'] == 'failed'


def test_failures_and_delivery_retry(setup):
    ctx, listing, detail = setup
    ctx.textgen = None
    asyncio.run(runner.run_habr_pass(ctx))
    assert ctx.db.habr_get('1')['status'] == 'pending'
    def fail(*args):
        raise RuntimeError('failed')
    ctx.textgen = SimpleNamespace(analyze_vacancy=fail)
    asyncio.run(runner.run_habr_pass(ctx))
    assert ctx.db.habr_get('1')['status'] == 'pending'
    ctx.textgen.analyze_vacancy = lambda *args: {'score': 90, 'reason': 'yes'}
    ctx.notifier.send.side_effect = RuntimeError('send')
    asyncio.run(runner.run_habr_pass(ctx))
    assert ctx.db.habr_get('1')['status'] == 'matched' and not ctx.db.habr_get('1')['delivered_at']
    ctx.notifier.send.side_effect = None
    asyncio.run(runner.run_habr_pass(ctx))
    assert ctx.db.habr_get('1')['delivered_at']


def test_unavailable_and_duplicate(setup):
    ctx, listing, detail = setup
    listing.side_effect = runner.client.HabrUnavailable('offline')
    assert asyncio.run(runner.run_habr_pass(ctx))['errors'] == 1
    assert ctx.db.habr_get('1') is None
    listing.side_effect = None
    ctx.db.conn.execute("INSERT INTO hh_applications(vacancy_id,title,company,status,created_at) VALUES ('1','Recruiter','Company','sent','2026-01-01')")
    ctx.db.conn.commit()
    asyncio.run(runner.run_habr_pass(ctx))
    assert 'статус: sent' in ctx.notifier.send.await_args.args[0]


def test_callback_validation():
    assert parse_habr_callback('habrdefer:123') == ('habrdefer', '123')
    assert parse_habr_callback('habrapplied:123') == ('habrapplied', '123')
    assert parse_habr_callback('habrskip:' + '1' * 16) is None
    assert parse_habr_callback('habrskip:1x') is None


def test_seen_page_does_not_stop_pagination(setup):
    ctx, listing, detail = setup
    ctx.app.cfg.habr.max_pages = 3
    first = listing.return_value
    first['meta']['totalPages'] = 2
    second = {'list': [dict(first['list'][0], id=2)],
              'meta': {'currentPage': 2, 'totalPages': 2}}
    ctx.db.habr_insert({'habr_id': '1', 'title': 'Recruiter'}, 'filtered')
    listing.side_effect = [first, second]
    result = asyncio.run(runner.run_habr_pass(ctx))
    assert result['pages'] == 2 and ctx.db.habr_get('2') is not None


def test_analysis_outage_preserves_attempts_and_stops_pass(setup):
    ctx, listing, detail = setup
    listing.return_value['list'].append(dict(listing.return_value['list'][0], id=2))
    def fail(*args):
        raise RuntimeError('provider unavailable')
    ctx.textgen.analyze_vacancy = fail
    for _ in range(ctx.app.cfg.habr.max_attempts + 1):
        result = asyncio.run(runner.run_habr_pass(ctx))
        assert result['pending'] == 2
        assert all(ctx.db.habr_get(str(i))['attempts'] == 0 for i in (1, 2))
        assert all(ctx.db.habr_get(str(i))['status'] == 'pending' for i in (1, 2))
    assert detail.await_count == ctx.app.cfg.habr.max_attempts + 1
    assert sum(ctx.db.habr_get(str(i))['llm_errors'] for i in (1, 2)) == detail.await_count


def test_analysis_failure_moves_behind_healthy_vacancy(setup):
    ctx, listing, detail = setup
    listing.return_value['list'].append(dict(listing.return_value['list'][0], id=2, title='Healthy'))

    def analyze(text, profile):
        if 'Healthy' not in text:
            raise RuntimeError('vacancy failure')
        return {'score': 90, 'reason': 'yes'}

    ctx.textgen.analyze_vacancy = analyze
    asyncio.run(runner.run_habr_pass(ctx))
    assert ctx.db.habr_get('1')['llm_errors'] == 1
    assert ctx.db.habr_get('1')['attempts'] == 0
    assert ctx.db.habr_get('2')['status'] == 'pending'
    asyncio.run(runner.run_habr_pass(ctx))
    assert ctx.db.habr_get('2')['status'] == 'matched'
    assert ctx.db.habr_get('1')['attempts'] == 0


def test_analysis_failure_eventually_sets_error(setup):
    ctx, listing, detail = setup
    ctx.app.cfg.habr.max_llm_errors = 3

    def fail(*args):
        raise RuntimeError('vacancy failure')

    ctx.textgen.analyze_vacancy = fail
    for count in range(1, 4):
        asyncio.run(runner.run_habr_pass(ctx))
        row = ctx.db.habr_get('1')
        assert row['llm_errors'] == count and row['attempts'] == 0
        assert row['status'] == ('error' if count == 3 else 'pending')
    assert not ctx.db.habr_pending(10)


def test_unparsed_analysis_bumps_attempts(setup):
    ctx, listing, detail = setup
    ctx.textgen.analyze_vacancy = lambda *args: {'score': 0, 'reason': 'ответ LLM не распознан'}
    asyncio.run(runner.run_habr_pass(ctx))
    assert ctx.db.habr_get('1')['attempts'] == 1
    assert ctx.db.habr_get('1')['status'] == 'pending'
    asyncio.run(runner.run_habr_pass(ctx))
    assert ctx.db.habr_get('1')['attempts'] == 2
    assert ctx.db.habr_get('1')['status'] == 'failed'


def test_incomplete_divisions_reconsidered_and_explicit_filters(setup):
    ctx, listing, detail = setup
    base = listing.return_value['list'][0]
    listing.return_value['list'] = [
        dict(base, id=1, divisions=[]),
        dict(base, id=2, remoteWork=False),
        dict(base, id=3, archived=True),
        dict(base, id=4, divisions=[{'title': 'Other'}]),
        dict(base, id=5, publishedDate={'date': '2000-01-01T00:00:00Z'}),
        dict(base, id=6, remoteWork=None),
    ]
    result = asyncio.run(runner.run_habr_pass(ctx))
    assert result['incomplete'] == 1 and result['filtered'] == 3
    assert ctx.db.habr_get('1') is None
    assert ctx.db.habr_get('2')['status'] == 'matched'
    assert all(ctx.db.habr_get(str(i))['status'] == 'filtered' for i in (3, 4, 5))
    assert ctx.db.habr_get('6')['status'] == 'matched'
    listing.return_value['list'][0]['divisions'] = [{'title': 'Рекрутер'}]
    result = asyncio.run(runner.run_habr_pass(ctx))
    assert result['incomplete'] == 0 and ctx.db.habr_get('1')['status'] == 'matched'


def _derived_ctx(setup, monkeypatch, selected):
    ctx, listing, detail = setup
    ctx.app.cfg.habr.divisions = []
    ctx.app.profiles = {'p': SimpleNamespace(target_roles=['Recruiter'])}
    monkeypatch.setattr(runner, 'effective_divisions', AsyncMock(return_value=selected))
    base = listing.return_value['list'][0]
    listing.return_value['list'] = [dict(base, id=1), dict(base, id=2, divisions=[{'title': 'Бэкенд разработчик'}])]
    return ctx


def test_divisions_selected_by_profile_roles_filter_the_pass(setup, monkeypatch):
    """#186 (1б): пустой habr.divisions → отсев по специализациям, подобранным по ролям профиля."""
    ctx = _derived_ctx(setup, monkeypatch, ['Рекрутер'])
    asyncio.run(runner.run_habr_pass(ctx))
    assert ctx.db.habr_get('1')['status'] == 'matched' and ctx.db.habr_get('2')['status'] == 'filtered'


def test_no_selected_divisions_means_no_division_filter(setup, monkeypatch):
    """Подобрать не удалось (класс B) → фильтра нет, вакансии идут в скоринг, проход не падает."""
    ctx = _derived_ctx(setup, monkeypatch, [])
    asyncio.run(runner.run_habr_pass(ctx))
    assert ctx.db.habr_get('1')['status'] == 'matched' and ctx.db.habr_get('2')['status'] == 'matched'

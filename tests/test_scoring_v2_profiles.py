"""Profile isolation and onboarding regressions."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import core.scoring_v2 as scoring_v2
import core.scoring_v2_shadow as shadow
from core.config import Config, Profile
from core.context import AppContext
from core.language_req import candidate_languages
from core.remote_geo import allowed_countries, candidate_citizenship
from core.scoring_v2 import (
    FALLBACK_PRESET,
    all_remote_only,
    effective_scoring,
    format_accepting_profiles,
    missing_scoring_fields,
    validate_scoring_v2,
    validate_scoring_v2_split,
)
from core.scoring_v2_shadow_io import (
    compute_v2,
    init_scoring_v2,
    revalidate_scoring_v2,
    scoring_v2_enabled_for,
)


def profiles():
    common = {'format_preference': 'remote_only', 'location_region': 'ru',
              'employment_preference': 'full_time',
              'salary_expectations': [{'amount': 200000, 'currency': 'RUB', 'period': 'month'}]}
    owner = Profile(scoring={**common, 'preset': 'hr', 'grade': 'lead', 'location_country': 'Serbia',
                             'relocation_ready': ['Serbia'], 'adjacent_roles': [{'name': 'HR', 'pct': 50}]},
                    languages=['English C1'], citizenship=['Russia'], skills=['Python'],
                    filter_keywords=['recruit'])
    partner = Profile(direction='engineering', scoring={**common, 'grade': 'mid', 'relocation_ready': [],
                      'adjacent_roles': []}, languages=['German B2'], citizenship=['Germany'], filter_keywords=['developer'],
                      target_domains=['финтех', 'крипта', 'IT'])
    return owner, partner


def test_profiles_are_independent_and_valid():
    owner, partner = profiles()
    cfg = Config()
    assert validate_scoring_v2_split(cfg, {'owner': owner, 'partner': partner}) == ([], {})
    result = effective_scoring(partner)
    assert (result.preset, result.grades) == ('neutral', ('middle',))
    assert result.domain_tiers == {'fintech': 1, 'crypto': 1, 'it': 1}
    assert result.skills == result.relocation_ready == result.adjacent_roles == ()
    assert candidate_languages(partner) != candidate_languages(owner)
    assert candidate_languages(partner) == {'de'} and candidate_languages(Profile()) is None
    assert candidate_citizenship(Profile(), cfg) is None
    assert allowed_countries(Profile(), cfg) == set()
    assert allowed_countries(partner, cfg) != allowed_countries(owner, cfg)
    assert format_accepting_profiles({'owner': owner, 'partner': partner}, 'hybrid') == {}
    partner.scoring['format_preference'] = 'hybrid'
    assert list(format_accepting_profiles({'owner': owner, 'partner': partner}, 'hybrid')) == ['partner']


def test_all_remote_only_ignores_incomplete_profiles():
    owner, _ = profiles()
    assert not missing_scoring_fields(owner)
    assert all_remote_only({'owner': owner, 'incomplete': Profile()})
    assert not all_remote_only({'incomplete': Profile()})
    office = owner.model_copy(deep=True)
    office.scoring['format_preference'] = 'office'
    assert not all_remote_only({'owner': owner, 'office': office})


@pytest.mark.parametrize(('value', 'expected'), [('mid', 'middle'), ('jr', 'junior'), ('тимлид', 'lead'),
    ('senior/lead', 'lead'), ('team lead or vice president', 'c_level'),
    ('not senior', None), ('mid/unknown', None), ('Executive Search', None), ('midnight', None)])
def test_explicit_grade_only(value, expected):
    assert effective_scoring(Profile(scoring={'grade': value}, seniority='head')).grades == ((expected,) if expected else ())
    owner, _ = profiles()
    owner.scoring['grade'] = value
    _, checks = validate_scoring_v2_split(Config(), {'owner': owner})
    assert bool(checks.get('owner') and checks['owner'].invalid) is (expected is None)


def test_required_and_questionnaire_fields():
    owner, partner = profiles()
    assert missing_scoring_fields(partner) == []
    partner.scoring['format_preference'] = 'hybrid'
    assert missing_scoring_fields(partner) == ['location_country']
    empty = Profile(direction='engineering')
    assert missing_scoring_fields(empty) == ['grade', 'format_preference', 'location_region', 'location_country',
        'employment_preference', 'salary_expectations', 'relocation_ready', 'adjacent_roles', 'languages', 'citizenship',
        'filter_keywords']
    assert missing_scoring_fields(Profile())[0] == 'preset'
    assert effective_scoring(Profile(direction='engineering')).domain_tiers is None
    assert missing_scoring_fields(owner) == []


def test_fallback_preset_is_configured():
    assert FALLBACK_PRESET in Config().scoring_v2.presets


def test_split_derives_raw_once_per_profile(monkeypatch):
    owner, partner = profiles()
    derive = Mock(wraps=scoring_v2.derived_scoring_raw)
    monkeypatch.setattr(scoring_v2, 'derived_scoring_raw', derive)
    assert validate_scoring_v2_split(Config(), {'owner': owner, 'partner': partner}) == ([], {})
    assert derive.call_count == 2


def test_compute_caches_validation_and_refreshes_on_profile_replacement(monkeypatch):
    owner, partner = profiles()
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=Config(), profiles={'owner': owner}, profile=owner),
        textgen=SimpleNamespace(extract_match_facts=Mock(return_value={'tasks_fit': 1.0})),
        log=logging.getLogger(__name__), scoring_v2_enabled=True,
    )
    validate = Mock(wraps=shadow.validate_scoring_v2_split)
    monkeypatch.setattr(shadow, 'validate_scoring_v2_split', validate)

    async def run():
        assert await compute_v2(ctx, 'vacancy', owner, profile_key='owner') is not None
        assert await compute_v2(ctx, 'vacancy', owner, profile_key='owner') is not None
        assert validate.call_count == 1
        ctx.app.profiles['owner'] = partner
        assert await compute_v2(ctx, 'vacancy', partner, profile_key='owner') is not None
        assert validate.call_count == 2
        assert revalidate_scoring_v2(ctx)
        assert validate.call_count == 3
        assert await compute_v2(ctx, 'vacancy', partner, profile_key='owner') is not None
        assert validate.call_count == 3
        assert await init_scoring_v2(ctx)
        assert validate.call_count == 4

    asyncio.run(run())


def test_deleted_profile_is_not_logged_as_fixed(caplog):
    good, bad = profiles()
    bad.citizenship = []
    fixed = bad.model_copy(deep=True)
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=Config(), profiles={'good': good, 'bad': bad, 'fixed': fixed}, profile=good),
        notifier=SimpleNamespace(send=AsyncMock()), log=logging.getLogger(__name__),
    )
    assert asyncio.run(init_scoring_v2(ctx))
    del ctx.app.profiles['bad']
    fixed.citizenship = ['Germany']
    with caplog.at_level(logging.INFO, logger=ctx.log.name):
        assert revalidate_scoring_v2(ctx)
    assert not any('профиль bad исправлен' in record.message for record in caplog.records)
    assert any('профиль fixed исправлен' in record.message for record in caplog.records)


def test_incomplete_is_isolated_and_invalid_preset_alerts():
    owner, partner = profiles()
    partner.scoring = {}
    textgen = SimpleNamespace(extract_match_facts=Mock(return_value={'role_kind': 'target'}))
    ctx = SimpleNamespace(app=SimpleNamespace(cfg=Config(), profiles={'owner': owner, 'partner': partner}, profile=owner),
        textgen=textgen, notifier=SimpleNamespace(send=AsyncMock()), log=logging.getLogger('test.profiles'),
        scoring_v2_enabled=False)

    async def run():
        assert await init_scoring_v2(ctx)
        assert scoring_v2_enabled_for(ctx, 'owner') and not scoring_v2_enabled_for(ctx, 'partner')
        ctx.notifier.send.assert_not_awaited()
        assert await compute_v2(ctx, 'vacancy', partner, profile_key='partner') is None
        textgen.extract_match_facts.assert_not_called()
        assert await compute_v2(ctx, 'vacancy', owner, profile_key='owner') is not None
        partner.scoring = {**owner.scoring, 'preset': 'nope'}
        assert await init_scoring_v2(ctx)
        assert ctx.scoring_v2_disabled_profiles == frozenset({'partner'})
        ctx.notifier.send.assert_awaited_once()
    asyncio.run(run())


def test_neutral_domains_and_copy():
    assert effective_scoring(Profile(direction='engineering')).preset == 'neutral'
    sp = effective_scoring(Profile(direction='engineering', target_domains=['финтех', 'крипта', 'IT']))
    assert sp.domain_tiers == {'fintech': 1, 'crypto': 1, 'it': 1}
    assert effective_scoring(Profile(direction='engineering')).domain_tiers is None
    presets = Config().scoring_v2.presets
    assert set(presets['neutral']['scales']['domain'].values()) == {0.5}
    assert presets['neutral']['scales']['startup_risk_domains'] == []
    presets['neutral']['weights']['tasks'] = 0
    assert presets['hr']['weights']['tasks'] != 0


def test_direction_validation_warns_and_leaves_preset_missing(caplog):
    assert Profile(direction='engineering').direction == 'engineering'
    with caplog.at_level(logging.WARNING):
        profile = Profile(direction='hrr')
    assert profile.direction == ''
    assert 'Invalid profile direction' in caplog.text
    assert effective_scoring(profile).preset is None
    assert 'preset' in missing_scoring_fields(profile)


def test_malformed_profile_is_isolated():
    good, bad = profiles()
    bad.citizenship = 42
    errors, checks = validate_scoring_v2_split(Config(), {'good': good, 'bad': bad})
    assert errors == [] and set(checks) == {'bad'}
    assert checks['bad'].invalid and not checks['bad'].missing
    assert any('bad' in error for error in validate_scoring_v2(Config(), {'good': good, 'bad': bad}))


def test_invalid_profile_state_declared_on_context():
    assert AppContext.__dataclass_fields__['scoring_v2_invalid_profiles'].default_factory() == {}


def test_invalid_details_changed_alert_and_incomplete_log_once(caplog):
    good, bad = profiles()
    bad.citizenship = []
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=Config(), profiles={'good': good, 'bad': bad}, profile=good),
        notifier=SimpleNamespace(send=AsyncMock()),
        textgen=SimpleNamespace(extract_match_facts=Mock()),
        log=logging.getLogger('test.profile_changes'),
    )

    async def run():
        with caplog.at_level(logging.WARNING, logger=ctx.log.name):
            assert await init_scoring_v2(ctx)
            for _ in range(3):
                assert await compute_v2(ctx, 'vacancy', bad, profile_key='bad') is None
        assert sum('неполный' in record.message for record in caplog.records) == 1
        ctx.notifier.send.assert_not_awaited()
        bad.scoring['grade'] = 'not senior'
        assert revalidate_scoring_v2(ctx)
        await asyncio.sleep(0)
        assert ctx.notifier.send.await_count == 1
        first = ctx.scoring_v2_invalid_profiles['bad']
        bad.scoring['grade'] = 'Executive Search'
        assert revalidate_scoring_v2(ctx)
        await asyncio.sleep(0)
        assert ctx.notifier.send.await_count == 2
        assert ctx.scoring_v2_invalid_profiles['bad'] != first
        assert revalidate_scoring_v2(ctx)
        await asyncio.sleep(0)
        assert ctx.notifier.send.await_count == 2

    asyncio.run(run())


@pytest.mark.parametrize('answer', [[], False])
def test_empty_relocation_is_filled(answer):
    _, profile = profiles()
    profile.scoring['relocation_ready'] = answer
    assert missing_scoring_fields(profile) == []
    assert effective_scoring(profile).relocation_ready == ()
    assert validate_scoring_v2(Config(), {'p': profile}) == []


@pytest.mark.parametrize('field', ['relocation_ready', 'adjacent_roles'])
@pytest.mark.parametrize('absent', [False, True])
def test_absent_or_none_empty_answers_are_missing(field, absent):
    _, profile = profiles()
    if absent:
        del profile.scoring[field]
    else:
        profile.scoring[field] = None
    assert missing_scoring_fields(profile) == [field]


def test_incomplete_profile_revalidates_without_alert(caplog):
    good, bad = profiles()
    bad.citizenship = []
    ctx = SimpleNamespace(
        app=SimpleNamespace(cfg=Config(), profiles={'good': good, 'bad': bad}, profile=good),
        notifier=SimpleNamespace(send=AsyncMock()),
        textgen=SimpleNamespace(extract_match_facts=Mock(return_value={'tasks_fit': 1.0})),
        log=logging.getLogger(__name__),
    )
    assert missing_scoring_fields(bad) == ['citizenship']
    assert asyncio.run(init_scoring_v2(ctx))
    assert ctx.scoring_v2_disabled_profiles == {'bad'}
    ctx.notifier.send.assert_not_awaited()
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=ctx.log.name):
        assert asyncio.run(compute_v2(ctx, 'vacancy', bad, profile_key='bad')) is None
    assert any(record.levelno == logging.DEBUG and "неполный" in record.message for record in caplog.records)
    assert not any(record.levelno >= logging.WARNING for record in caplog.records)
    ctx.textgen.extract_match_facts.assert_not_called()
    assert asyncio.run(compute_v2(ctx, 'vacancy', good, profile_key='good')) is not None
    bad.citizenship = ['Germany']
    assert revalidate_scoring_v2(ctx)
    assert ctx.scoring_v2_disabled_profiles == frozenset()


def _warn_ctx(profiles, profile):
    return SimpleNamespace(app=SimpleNamespace(cfg=Config(), profiles=profiles, profile=profile),
                           notifier=SimpleNamespace(send=AsyncMock()), log=logging.getLogger('test.noprofile'))


def test_no_incomplete_warning_before_first_profile(caplog):
    ctx = _warn_ctx({}, Profile())    # чистая установка: профиля «default» ещё нет
    with caplog.at_level(logging.WARNING, logger='test.noprofile'):
        asyncio.run(init_scoring_v2(ctx))
        revalidate_scoring_v2(ctx)
    assert not any('неполный' in record.message for record in caplog.records)


def test_incomplete_existing_profile_still_warns(caplog):
    ctx = _warn_ctx({}, Profile(name='Иван', headline='HR'))   # профиль есть, но не дозаполнен
    with caplog.at_level(logging.WARNING, logger='test.noprofile'):
        asyncio.run(init_scoring_v2(ctx))
    assert any('неполный' in record.message for record in caplog.records)

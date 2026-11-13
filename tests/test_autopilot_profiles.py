import pytest
from test_scoring_v2_profiles import profiles

import core.autopilot as autopilot
from core.autopilot import _format_block, _office_countries, autopilot_checks
from core.config import Config, Profile, TgOutreachCfg


def checks(text, profile, others=None):
    return {item.name: item for item in autopilot_checks(
        text, profile, Config(), profiles=others or {'p': profile}, score=90,
    )}


def test_incomplete_profile_blocks_before_other_checks():
    profile = Profile()
    assert not checks('remote', profile)['profile_complete'].ok


@pytest.mark.parametrize(('preference', 'text', 'ok'), [
    ('hybrid', 'Hybrid in Belgrade', True),
    ('hybrid', 'Work in office in Belgrade', False),
    ('office', 'Hybrid in Belgrade', True),
    ('office', 'Work in office in Belgrade', True),
    ('any', 'Work in office in Berlin', False),
    ('any', 'Work in office', False),
    ('office', 'Remote', True),
])
def test_profile_format_and_office_country(preference, text, ok):
    profile, _ = profiles()
    profile.scoring.update(format_preference=preference, relocation_ready=[])
    assert checks(text, profile)['format'].ok is ok


@pytest.mark.parametrize(('grade', 'text', 'ok'), [
    ('intern', 'Intern', True), ('intern', 'Junior developer', True),
    ('junior', 'Intern', False), ('junior', 'Junior developer', True),
    ('junior', 'без опыта', False), ('middle', 'Junior developer', False),
    ('senior', 'Assistant designer', False), ('senior', 'Developer\nRemote\nSupport the assistant', True),
    ('senior', 'Senior Executive Assistant', True), ('senior', 'Assistant Director', True),
    ('senior', 'помощник руководителя', True), ('senior', 'Ассистент HR', False),
])
def test_grade_by_candidate(grade, text, ok):
    profile, _ = profiles()
    profile.scoring['grade'] = grade
    assert checks(text, profile)['grade'].ok is ok


def test_required_languages_follow_profile_and_legacy_config_loads():
    profile, _ = profiles()
    assert not checks('German required', profile)['languages'].ok
    profile.languages.append('German B2')
    assert checks('German required', profile)['languages'].ok
    assert checks('Spanish is a plus', profile)['languages'].ok
    assert 'autopilot_forbidden_languages' not in TgOutreachCfg.model_validate(
        {'autopilot_forbidden_languages': ['german']}).model_dump()


def test_roles_from_all_profiles_and_word_boundaries():
    profile, other = profiles()
    other.target_roles = ['Designer']
    other.scoring['adjacent_roles'] = [{'name': 'Illustrator', 'pct': 50}]
    group = {'winner': profile, 'other': other}
    assert not checks('Jobs\n- Designer\n- Illustrator', profile, group)['single_vacancy'].ok
    assert checks('Jobs\n- redesigning\n- illustratorish', profile, group)['single_vacancy'].ok


@pytest.mark.parametrize(('text', 'countries'), [
    ('Work in office; clients in Serbia', set()),
    ('Work in office; market in Serbia', set()),
    ('Office in Belgrade, Serbia', {'RS'}),
    ('Локация: Белград, Сербия', {'RS'}),
    ('Офисная работа, клиенты из Сербии и ЕС', set()),
    ('Локация: Белград, офис', {'RS'}),
    ('Hybrid in Belgrade; headquarters in Germany', {'RS'}),
    ('Hybrid in Belgrade; office in Berlin', {'RS', 'DE'}),
])
def test_office_countries_are_tied_to_location_clause(text, countries):
    assert _office_countries(text) == countries


def test_office_country_unknown_and_mixed_remote_is_not_a_bypass():
    profile, _ = profiles()
    profile.scoring.update(format_preference='hybrid', relocation_ready=[])
    assert _format_block('Work in office; clients in Serbia', profile, Config()) == 'формат не подходит профилю'
    profile.scoring['format_preference'] = 'office'
    assert _format_block('Work in office; clients in Serbia', profile, Config()) == 'страна офиса не распознана'
    assert _format_block('Hybrid in Berlin; remote work one day a week', profile, Config()) == 'офис вне стран профиля'
    assert _format_block('Hybrid in Belgrade; headquarters in Germany', profile, Config()) is None


@pytest.mark.parametrize('text', [
    'Hybrid in Berlin; remote work one day a week',
    'Work in office in Berlin; remote work one day a week',
])
def test_remote_only_rejects_mixed_remote_and_office_formats(text):
    profile, _ = profiles()
    profile.scoring['format_preference'] = 'remote_only'
    assert not checks(text, profile)['format'].ok
    assert checks(text + '; relocation package and visa', profile)['format'].ok


@pytest.mark.parametrize(('text', 'ok'), [
    ('Удалённо. Не гибрид, не офис', True),
    ('Remote-first, офис в Москве для желающих', True),
    ('Удалённо, офис в Москве опционально', True),
    ('Удалённо, офис в Москве доступен по желанию', True),
    ('Remote, working in the office is optionally available', True),
    ('Удалённо, офис в Москве доступен для всех сотрудников по желанию', True),
    ('Удалённо, офис в Москве доступен для всех сотрудников компании по желанию', False),
    ('Работа удалённая, есть коворкинг/офис в Белграде', True),
    ('Hybrid in Berlin; remote work one day a week', False),
    ('Удалённо, но 2 дня в неделю в офисе обязательно', False),
    ('Remote; not a hybrid position', True),
    ('Remote; hybrid in Berlin', False),
    ('Remote, hybrid required, office optional', False),
    ('Remote, optional hybrid work', True),
    ('Remote, optionally hybrid work', True),
    ('Remote, optional office in Berlin', True),
    ('Удалённо, возможен гибрид', True),
    ('Удалённо, возможна работа в офисе', True),
    ('Удалённо, возможно в офисе', True),
    ('Удалённо, можно работать из офиса', True),
    ('Удалённо, опциональный гибрид', True),
    ('Удалённо, по желанию гибрид', True),
    ('Удалённо, при желании гибрид', True),
    ('Remote, possible hybrid', True),
    ('Remote, optional hybrid, work in office', False),
    ('Remote, optional work in office, hybrid required', False),
    ('Remote, no experience required for hybrid', False),
    ('Remote, no experience required for working in the office', False),
    ('Remote; hybrid is not required', True),
    ('Remote; hybrid not mandatory', True),
    ('Remote; hybrid is not mandatory', True),
    ('Удалённо; гибрид не обязательно', True),
    ('не только удалённо, офис обязателен', False),
    ('Remote, office required', False),
    ('Remote, office is mandatory', False),
    ('Удалённо, офис в г. Москва обязателен', False),
    ('Удалённо, офис в Москве обязателен', False),
    ('Remote, office in Berlin is mandatory', False),
    ('Remote, office in Berlin is required', False),
    ('Удалённо, офис в Москве не обязателен', True),
    ('Remote, office in Berlin is not mandatory', True),
    ('Удалённо, обязательно присутствие в офисе', False),
    ('Удалённо, обязательно в офисе', False),
    ('Удалённо, не обязательно в офисе', True),
    ('Удалённо, не обязательно присутствие в офисе', True),
    ('Удалённо, в офисе обязательно', False),
    ('Remote, must be in the office', False),
    ('Remote, must work from office', False),
    ('Remote, office is not mandatory', True),
    ('Remote; hybrid optional', True),
    ('Удалённо, офис не обязателен', True),
    ('Remote; working in the office optional', True),
    ('Remote, для желающих офис в Москве', True),
])
def test_remote_only_counts_only_required_office_signals(text, ok):
    profile, _ = profiles()
    profile.scoring['format_preference'] = 'remote_only'
    assert checks(text, profile)['format'].ok is ok


@pytest.mark.parametrize('abbreviation', ['г.', 'ул.', 'пр.', 'д.', 'e.g.', 'i.e.', 'St.'])
def test_format_clause_keeps_abbreviations(abbreviation):
    text = f'Remote, office in {abbreviation} Berlin is mandatory. Next sentence'
    assert autopilot._FORMAT_CLAUSE.split(text) == [
        'Remote', f' office in {abbreviation} Berlin is mandatory', ' Next sentence',
    ]


@pytest.mark.parametrize('preference', ['office', 'any', 'remote_only'])
def test_relocation_offer_bypasses_office_country(preference):
    profile, _ = profiles()
    profile.scoring.update(format_preference=preference, location_country='Armenia', relocation_ready=[])
    text = 'Офис в Лимассоле, Кипр. Релокационный пакет и виза'
    assert checks(text, profile)['format'].ok


def test_relocation_does_not_bypass_format_preference():
    profile, _ = profiles()
    profile.scoring['format_preference'] = 'hybrid'
    text = 'Офис в Лимассоле, Кипр. Релокационный пакет и виза'
    assert _format_block(text, profile, Config()) == 'формат не подходит профилю'


def test_legacy_config_keys_are_accepted():
    config = Config.model_validate({'tg_monitor': {'filter': {'require_remote': True}},
                                    'hh': {'search': {'schedule': 'remote'}},
                                    'tg_outreach': {'autopilot_forbidden_languages': ['german']}})
    assert config.tg_monitor.filter.require_remote is True
    assert config.hh.search.schedule == 'remote'
    assert 'autopilot_forbidden_languages' not in config.tg_outreach.model_dump()


def test_role_bullets_require_word_boundaries_and_allow_russian_inflection():
    profile, _ = profiles()
    profile.direction = 'engineering'
    profile.target_roles = ['HR', 'рекрутер']
    assert checks('Jobs\n- HRBP processes\n- HRIS administration', profile)['single_vacancy'].ok
    assert not checks('Jobs\n- HR\n- рекрутера', profile)['single_vacancy'].ok


def test_direction_markers_do_not_add_roles():
    profile, _ = profiles()
    profile.direction = 'hr'
    profile.target_roles = ['Recruiter']
    profile.scoring['adjacent_roles'] = []
    assert checks('Jobs\n— Рекрутер\n— Сорсер\n— HR-менеджер', profile)['single_vacancy'].ok


@pytest.mark.parametrize(('direction', 'role', 'bullets', 'ok'), [
    ('hr', 'Recruiter', '— Подбор персонала в IT\n— Подбор персонала в регионах', True),
    ('engineering', 'Backend Developer', '— Backend на Go\n— Frontend на React', True),
    ('hr', 'Recruiter', '— Recruiter\n— Senior Recruiter', False),
])
def test_multiple_vacancies_use_only_complete_profile_roles(direction, role, bullets, ok):
    profile, _ = profiles()
    profile.direction = direction
    profile.target_roles = [role]
    profile.scoring['adjacent_roles'] = []
    assert checks('Vacancy\n' + bullets, profile)['single_vacancy'].ok is ok


def test_role_cache_uses_profile_identity_and_validated_adjacent_roles(monkeypatch):
    profile, _ = profiles()
    profile.target_roles = ['Designer']
    profile.scoring['adjacent_roles'] = [
        {'name': 'Illustrator', 'pct': 50}, {'name': 'Invalid role', 'pct': 101},
    ]
    original = autopilot.effective_scoring
    calls = []

    def count(candidate):
        calls.append(candidate)
        return original(candidate)

    monkeypatch.setattr(autopilot, 'effective_scoring', count)
    monkeypatch.setattr(autopilot, '_ROLE_CACHE', None)
    first = autopilot._profile_roles({'p': profile})
    assert 'Illustrator' in first
    assert 'Invalid role' not in first
    assert autopilot._profile_roles({'p': profile}) is first
    assert len(calls) == 1
    replacement = profile.model_copy(deep=True)
    autopilot._profile_roles({'p': replacement})
    assert len(calls) == 2

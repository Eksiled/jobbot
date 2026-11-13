import pytest
from test_scoring_v2_profiles import profiles

from core.autopilot import _office_countries, autopilot_checks, pre_score_block
from core.config import Config, Profile, TgOutreachCfg


def checks(text, profile, others=None):
    return {item.name: item for item in autopilot_checks(
        text, profile, Config(), profiles=others or {'p': profile}, score=90,
    )}


def test_incomplete_profile_blocks_before_other_checks():
    profile = Profile()
    assert pre_score_block('remote', profile, Config()).startswith('профиль неполный: ')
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
    ('Локация: Белград, офис', {'RS'}),
    ('Hybrid in Belgrade; headquarters in Germany', {'RS'}),
    ('Hybrid in Belgrade; office in Berlin', {'RS', 'DE'}),
])
def test_office_countries_are_tied_to_location_clause(text, countries):
    assert _office_countries(text) == countries


def test_office_country_unknown_and_mixed_remote_is_not_a_bypass():
    profile, _ = profiles()
    profile.scoring.update(format_preference='hybrid', relocation_ready=[])
    assert pre_score_block('Work in office; clients in Serbia', profile, Config()) == 'формат не подходит профилю'
    profile.scoring['format_preference'] = 'office'
    assert pre_score_block('Work in office; clients in Serbia', profile, Config()) == 'страна офиса не распознана'
    assert pre_score_block('Hybrid in Berlin; remote work one day a week', profile, Config()) == 'офис вне стран профиля'
    assert pre_score_block('Hybrid in Belgrade; headquarters in Germany', profile, Config()) is None


def test_role_bullets_require_word_boundaries_and_allow_russian_inflection():
    profile, _ = profiles()
    profile.target_roles = ['рекрутер']
    assert checks('Jobs\n- HRBP processes\n- HRIS administration', profile)['single_vacancy'].ok
    assert not checks('Jobs\n- HR\n- рекрутера', profile)['single_vacancy'].ok

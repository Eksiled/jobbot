import asyncio
import logging
from types import SimpleNamespace

import pytest

from core.config import Config, HhCfg, PostSearchDiscoveryCfg, Profile, ResumeBinding, TgFilterCfg
from core.onboard import build_profile_yaml
from core.relocation import RELOC_ABROAD, RELOC_OK, relocation_verdict
from core.scoring import build_hh_search, default_queries
from part_hh.runner import _hh_search_has_roles
from part_tg_monitor import _classify
from part_tg_monitor.post_search_io import _profile_queries


def test_profile_roles_queries_and_yaml():
    profiles = {'a': Profile(target_roles=['Designer', 'Engineer']),
                'b': Profile(target_roles=['designer', 'Writer'])}
    assert default_queries(profiles) == ['Designer', 'Engineer', 'Writer']
    app = SimpleNamespace(profiles=profiles)
    assert _profile_queries(app, []) == ['Designer', 'Engineer', 'Writer']
    assert _profile_queries(app, [' custom ']) == ['custom']
    assert _profile_queries(SimpleNamespace(profiles={}), []) == []
    assert PostSearchDiscoveryCfg().queries == []
    data = {'filter_keywords': ['Designer', 'дизайнер'], 'role_exclude': ['sales']}
    profile = Profile.model_validate(build_profile_yaml(data))
    assert profile.filter_keywords == data['filter_keywords']
    assert profile.role_exclude == data['role_exclude']


def test_hh_binding_empty_roles_does_not_inherit(caplog):
    cfg = HhCfg()
    cfg.search.professional_role = [118]
    binding = ResumeBinding(key='designer', title='Designer', profile='config/profile.yaml')
    with caplog.at_level(logging.WARNING):
        search = build_hh_search(cfg, [binding], {})
    assert not _hh_search_has_roles(search)
    assert 'no HH professional roles' in caplog.text
    assert _hh_search_has_roles(build_hh_search(cfg, [], {}))


def test_relocation_ready_maps_country_names_and_codes(caplog):
    text = 'On-site in Berlin'
    assert relocation_verdict(text, 'Yerevan', ['Germany']) == RELOC_OK
    assert relocation_verdict(text, 'Yerevan', ['DE']) == RELOC_OK
    assert relocation_verdict(text, 'Yerevan', ['unknown country']) == RELOC_ABROAD
    assert 'Unknown relocation country' in caplog.text


def test_ats_probe_requires_input_path(monkeypatch):
    import sys

    from scripts.ats_hr_probe import main

    monkeypatch.setattr(sys, 'argv', ['ats_hr_probe.py'])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2


@pytest.mark.parametrize('verdicts, expected', [
    ([(False, 'first'), (True, 'second')], ('relevant', 'second')),
    ([(False, 'first'), (False, 'last')], ('rejected', 'last')),
    ([RuntimeError(), RuntimeError(), (False, 'last')], ('error', 'LLM недоступен — вакансия не переслана')),
    ([RuntimeError(), RuntimeError(), (True, 'yes')], ('relevant', 'yes')),
])
def test_tg_relevance_checks_profiles_and_preserves_failures(monkeypatch, verdicts, expected):
    profiles = {'a': Profile(), 'b': Profile()}
    calls = []
    results = iter(verdicts)

    def relevance(text, profile):
        calls.append(profile)
        result = next(results)
        if isinstance(result, Exception):
            raise result
        return result

    async def no_sleep(_):
        pass

    monkeypatch.setattr('part_tg_monitor.asyncio.sleep', no_sleep)
    f = TgFilterCfg(keywords=['designer'])
    app = SimpleNamespace(cfg=SimpleNamespace(tg_monitor=SimpleNamespace(filter=f)),
                          profiles=profiles, profile=profiles['a'])
    ctx = SimpleNamespace(app=app, textgen=SimpleNamespace(relevance=relevance),
                          log=logging.getLogger(__name__))
    status, _, reason = asyncio.run(_classify(ctx, 'Designer remote'))
    assert (status, reason) == expected
    assert calls[-1] is profiles['b']


def test_autopilot_employment_and_geo():
    from core.autopilot import autopilot_checks

    cfg = Config()
    profile = Profile(citizenship=['Germany'], scoring={'employment_preference': 'part_time',
                                                       'location_country': 'Germany'})
    def check(text, name):
        return next(c.ok for c in autopilot_checks(text, profile, cfg, profiles={'a': profile}, score=90)
                    if c.name == name)
    assert check('part-time role', 'full_time')
    profile.scoring['employment_preference'] = 'full_time'
    assert not check('part-time role', 'full_time')
    assert check('Must be based in Germany', 'no_location_restriction')
    assert not check('Must be based in a country', 'no_location_restriction')

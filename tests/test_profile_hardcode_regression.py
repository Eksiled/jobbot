import asyncio
import logging
from types import SimpleNamespace

import pytest

from core.config import (
    Config,
    HhCfg,
    NegationCfg,
    PostSearchDiscoveryCfg,
    Profile,
    ResumeBinding,
    TgFilterCfg,
)
from core.onboard import build_profile_yaml
from core.relocation import OFFICE_CUT_REASON, RELOC_ABROAD, RELOC_OK, relocation_verdict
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
    assert _profile_queries(SimpleNamespace(profiles={}, profile=Profile(target_roles=['Analyst'])), []) == ['Analyst']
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


def test_missing_hh_roles_decision():
    from part_hh.runner import missing_roles_alert_decision

    empty = ResumeBinding(key='a', title='A', profile='a.yaml')
    full = ResumeBinding(key='b', title='B', profile='b.yaml', professional_role=[1])
    assert missing_roles_alert_decision([empty, full], [], {'b'}) == ({'a'}, {'b'})
    assert missing_roles_alert_decision([empty], [], {'a'}) == (set(), set())
    assert missing_roles_alert_decision([], [], set()) == ({'__single__'}, set())
    assert missing_roles_alert_decision([], [1], {'__single__'}) == (set(), {'__single__'})


def test_hh_alert_persists_and_retries_failure():
    import json

    from part_hh.runner import _alert_missing_roles

    class DB:
        data = {}
        def get_meta(self, key):
            return self.data.get(key)
        def set_meta(self, key, value):
            self.data[key] = value

    class Notifier:
        calls = 0
        async def send(self, text):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError('send failed')
            return 123

    binding = ResumeBinding(key='a', title='A', profile='a.yaml')
    cfg = Config(resumes=[binding])
    db, notifier = DB(), Notifier()
    ctx = SimpleNamespace(app=SimpleNamespace(cfg=cfg), db=db, notifier=notifier,
                          log=logging.getLogger(__name__))
    asyncio.run(_alert_missing_roles(ctx))
    assert not db.data
    asyncio.run(_alert_missing_roles(ctx))
    asyncio.run(_alert_missing_roles(ctx))
    assert notifier.calls == 2
    assert json.loads(db.data['hh_roles_missing_alerted']) == ['a']
    cfg.resumes[0].professional_role = [1]
    asyncio.run(_alert_missing_roles(ctx))
    assert json.loads(db.data['hh_roles_missing_alerted']) == []
    cfg.resumes[0].professional_role = []
    asyncio.run(_alert_missing_roles(ctx))
    assert notifier.calls == 3


def test_overlapping_missing_hh_roles_alerts_send_once(monkeypatch):
    import json

    import part_hh.runner as runner

    class DB:
        def __init__(self):
            self.data = {}

        def get_meta(self, key):
            return self.data.get(key)

        def set_meta(self, key, value):
            self.data[key] = value

    async def run():
        monkeypatch.setattr(runner, '_missing_roles_alert_lock', asyncio.Lock())
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def send(message):
            calls.append(message)
            entered.set()
            await release.wait()
            return 123

        db = DB()
        cfg = Config(resumes=[ResumeBinding(key='a', title='A', profile='a.yaml')])
        ctx = SimpleNamespace(app=SimpleNamespace(cfg=cfg), db=db,
                              notifier=SimpleNamespace(send=send), log=logging.getLogger(__name__))
        first = asyncio.create_task(runner._alert_missing_roles(ctx))
        await entered.wait()
        second = asyncio.create_task(runner._alert_missing_roles(ctx))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)
        assert len(calls) == 1
        assert json.loads(db.data['hh_roles_missing_alerted']) == ['a']

    asyncio.run(run())


def test_relocation_ready_maps_country_names_and_codes(caplog, monkeypatch):
    from core import remote_geo

    monkeypatch.setattr(remote_geo, '_warned_relocation', set())
    cfg = Config()
    cfg.scoring_v2.country_groups = {'EU': ['Germany', 'France']}
    cfg.scoring_v2.country_aliases = {'Deutschland': 'Germany'}
    text = 'On-site in Berlin'
    for value in ('EU', 'Germany', 'DE', 'Deutschland'):
        codes = remote_geo.relocation_ready_codes(Profile(scoring={'relocation_ready': [value]}), cfg)
        assert relocation_verdict(text, 'Yerevan', codes) == RELOC_OK
    codes = remote_geo.relocation_ready_codes(Profile(scoring={'relocation_ready': ['EU']}), cfg)
    assert relocation_verdict('On-site in Dubai', 'Yerevan', codes) == RELOC_ABROAD
    for _ in range(3):
        codes = remote_geo.relocation_ready_codes(Profile(scoring={'relocation_ready': ['unknown country']}), cfg)
        assert relocation_verdict(text, 'Yerevan', codes) == RELOC_ABROAD
    assert caplog.text.count('Unknown relocation country') == 1


def test_no_direction_warns_once_and_does_not_use_legacy_target(monkeypatch, caplog):
    import core.direction as direction

    monkeypatch.setattr(direction, '_warned_no_directions', False)
    app = SimpleNamespace(profiles={}, profile=Profile(), cfg=Config())
    with caplog.at_level(logging.WARNING, logger='core.direction'):
        assert direction.active_directions(app) == []
        assert direction.active_directions(app) == []
    assert caplog.text.count('no profile direction configured') == 1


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
    profiles = {'a': Profile(filter_keywords=['designer']), 'b': Profile(filter_keywords=['designer'])}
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
    f = TgFilterCfg()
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
    profile.scoring['employment_preference'] = ['full_time', 'contract']
    assert not check('part-time role', 'full_time')
    profile.scoring['employment_preference'] = ['full_time', 'part_time']
    assert check('part-time role', 'full_time')
    assert check('Must be based in Germany', 'no_location_restriction')
    assert not check('Must be based in a country', 'no_location_restriction')


# --- #148 п.2: keyword-гейт только из профилей ---------------------------------------

def test_profile_keyword_gate_any_profile_and_union():
    from part_tg_monitor.filtering import (
        NO_PROFILE_KEYWORDS_REASON,
        profile_keyword_gate,
        union_keywords,
    )

    profiles = {'a': Profile(filter_keywords=['designer', 'дизайнер'], role_exclude=['junior']),
                'b': Profile(filter_keywords=['designer', 'illustrator']),
                'empty': Profile()}
    gate = profile_keyword_gate('Senior Designer / Illustrator', profiles, [], NegationCfg())
    assert gate.passed and gate.profiles == ('a', 'b')
    assert gate.matched == ('designer', 'illustrator')
    gate = profile_keyword_gate('Junior designer', profiles, [], NegationCfg())
    assert gate.profiles == ('b',) and gate.excluded == {'a': 'junior'}
    # role_exclude — с начала слова (как ключи), не подстрокой
    assert profile_keyword_gate('Designer, nonjunior team', {'a': profiles['a']}, [], NegationCfg()).passed
    gate = profile_keyword_gate('Junior designer', {'a': profiles['a']}, [], NegationCfg())
    assert not gate.passed and gate.reason == 'role_exclude: junior'
    gate = profile_keyword_gate('Backend developer', profiles, [], NegationCfg())
    assert not gate.passed and gate.reason == NO_PROFILE_KEYWORDS_REASON
    # глобальные стоп-слова режут для всех
    gate = profile_keyword_gate('Designer #resume', profiles, ['#resume'], NegationCfg())
    assert not gate.passed and gate.stop_word == '#resume' and gate.reason == 'стоп-слово: #resume'
    # профиль без ключей ничего не пропускает (keyword_match пропустил бы пустой список)
    assert not profile_keyword_gate('Designer', {'empty': Profile()}, [], NegationCfg()).passed
    assert not profile_keyword_gate('Designer', {}, [], NegationCfg()).passed
    # ключи — по началу слова, @упоминания не считаются
    assert not profile_keyword_gate('Backend, contact @designer_bob', {'b': profiles['b']}, [], NegationCfg()).passed
    assert union_keywords(profiles) == ['designer', 'дизайнер', 'illustrator']


def test_gate_excludes_without_keyword_hit_preserving_reason():
    from part_tg_monitor.filtering import NO_PROFILE_KEYWORDS_REASON, profile_keyword_gate

    profiles = {'design': Profile(filter_keywords=['designer'], role_exclude=['junior'])}
    gate = profile_keyword_gate('Junior backend developer', profiles, [], NegationCfg())
    assert not gate.passed
    assert gate.excluded == {'design': 'junior'}
    assert gate.reason == NO_PROFILE_KEYWORDS_REASON

    profiles['pm'] = Profile(filter_keywords=['developer'], role_exclude=['backend'])
    gate = profile_keyword_gate('Junior backend developer', profiles, [], NegationCfg())
    assert gate.excluded == {'design': 'junior', 'pm': 'backend'}
    assert gate.reason == 'role_exclude: backend'


def test_gate_eligible_profiles_fallback_and_stop_words():
    from part_tg_monitor.filtering import gate_eligible_profiles

    profiles = {'a': Profile(filter_keywords=['designer'], role_exclude=['junior']),
                'b': Profile(filter_keywords=['developer']), 'empty': Profile()}
    def eligible(text, fallback):
        return gate_eligible_profiles(text, profiles, ['spam'], llm_without_keywords=fallback, negation=NegationCfg())
    assert list(eligible('designer developer junior', True)) == ['b']
    assert list(eligible('junior vacancy', True)) == ['b']
    assert eligible('vacancy', False) == {}
    assert eligible('spam vacancy', True) == {}


def test_classify_office_cut_ignores_ineligible_office_profile():
    profiles = {'a': Profile(filter_keywords=['designer'], scoring={'format_preference': 'remote_only'}),
                'b': Profile(filter_keywords=['developer'], scoring={'format_preference': 'office'})}
    f = TgFilterCfg()
    ctx = SimpleNamespace(app=SimpleNamespace(cfg=SimpleNamespace(tg_monitor=SimpleNamespace(filter=f)),
                                               profiles=profiles, profile=profiles['a']),
                          textgen=None, log=logging.getLogger(__name__))
    status, _, reason = asyncio.run(_classify(ctx, 'Designer, работа в офисе'))
    assert status == 'rejected' and reason == OFFICE_CUT_REASON


def test_classify_skips_excluded_profile_without_keyword_hit():
    profiles = {'design': Profile(filter_keywords=['designer'], role_exclude=['junior']),
                'pm': Profile(filter_keywords=['project manager'])}
    asked = []

    def relevance(text, profile):
        asked.append(profile)
        return False, 'no'

    f = TgFilterCfg(llm_on_keyword_match_only=False)
    app = SimpleNamespace(cfg=SimpleNamespace(tg_monitor=SimpleNamespace(filter=f)),
                          profiles=profiles, profile=profiles['design'])
    ctx = SimpleNamespace(app=app, textgen=SimpleNamespace(relevance=relevance),
                          log=logging.getLogger(__name__))
    asyncio.run(_classify(ctx, 'Junior backend developer, remote'))
    assert asked == [profiles['pm']]


def test_tg_classify_asks_llm_only_for_keyword_passing_profiles(monkeypatch):
    profiles = {'design': Profile(filter_keywords=['designer']),
                'pm': Profile(filter_keywords=['project manager']),
                'empty': Profile()}
    asked = []

    def relevance(text, profile):
        asked.append(profile)
        return False, 'no'

    f = TgFilterCfg()
    app = SimpleNamespace(cfg=SimpleNamespace(tg_monitor=SimpleNamespace(filter=f)),
                          profiles=profiles, profile=profiles['design'])
    ctx = SimpleNamespace(app=app, textgen=SimpleNamespace(relevance=relevance),
                          log=logging.getLogger(__name__))
    status, matched, _ = asyncio.run(_classify(ctx, 'Designer, remote'))
    assert status == 'rejected' and matched == 'designer'
    assert asked == [profiles['design']]
    # нет ключа ни у одного профиля: LLM не зовём, причина — нейтральная
    asked.clear()
    status, _, reason = asyncio.run(_classify(ctx, 'Backend developer, remote'))
    assert (status, reason) == ('rejected', 'в посте нет ключевых слов профиля') and asked == []
    # llm_on_keyword_match_only=False: спрашиваем только профили с ключами
    f.llm_on_keyword_match_only = False
    asyncio.run(_classify(ctx, 'Backend developer, remote'))
    assert asked == [profiles['design'], profiles['pm']]


def test_global_keywords_deprecated_and_warned_once(monkeypatch, caplog):
    import core.config as config_module

    monkeypatch.setattr(config_module, '_GLOBAL_KEYWORDS_WARNED', False)
    with caplog.at_level(logging.WARNING, logger='core.config'):
        TgFilterCfg()
        assert 'deprecated' not in caplog.text
        cfg = TgFilterCfg(keywords=['recruit'], role_exclude=['mass'])
        TgFilterCfg(role_exclude=['mass'])
    assert cfg.keywords == ['recruit']   # старый YAML грузится
    assert caplog.text.count('deprecated and ignored') == 1
    assert 'filter_keywords' in caplog.text


def test_global_keywords_are_ignored_by_tg_gate():
    f = TgFilterCfg.model_construct(keywords=['designer'], role_exclude=[], stop_words=[], use_llm=False,
                                    llm_on_keyword_match_only=True, require_remote=False)
    app = SimpleNamespace(cfg=SimpleNamespace(tg_monitor=SimpleNamespace(filter=f)),
                          profiles={}, profile=Profile())
    ctx = SimpleNamespace(app=app, textgen=None, log=logging.getLogger(__name__))
    assert asyncio.run(_classify(ctx, 'Designer'))[0] == 'rejected'


def test_onboarding_keywords_live_in_profile_only():
    data = {'filter_keywords': ['designer'], 'role_exclude': ['sales']}
    profile = build_profile_yaml(data)
    assert profile['filter_keywords'] == ['designer'] and profile['role_exclude'] == ['sales']


def test_filter_keywords_required_role_exclude_optional():
    from core.scoring_v2 import REQUIRED_SCORING_FIELDS, missing_scoring_fields

    assert 'filter_keywords' in REQUIRED_SCORING_FIELDS
    assert 'role_exclude' not in REQUIRED_SCORING_FIELDS
    assert 'filter_keywords' in missing_scoring_fields(Profile())
    assert 'filter_keywords' in missing_scoring_fields(Profile(filter_keywords=['  ']))
    assert 'filter_keywords' not in missing_scoring_fields(Profile(filter_keywords=['designer'],
                                                                   role_exclude=[]))

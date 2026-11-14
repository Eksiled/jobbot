
"""HH-гейт: гранулярная причина среза (role_exclude vs нет ключей профиля).

Перескрин должен различать «правильно выкинули нецелевую роль» и «нет ключей профиля»
(класс B: не схлопывать разные вердикты в один непрозрачный skip_reason).
Ключи и role_exclude — только из профилей (#148 п.2).
"""
from types import SimpleNamespace

from core.config import NegationCfg
from part_hh.runner import HH_NO_KEYWORDS_REASON, gate_skip_reason
from part_tg_monitor.filtering import profile_keyword_gate

HR = SimpleNamespace(filter_keywords=["рекрут", "менеджер по подбору", "hr менеджер"],
                     role_exclude=["массов", "mass hiring"])
PM = SimpleNamespace(filter_keywords=["project manager", "руководитель проектов"], role_exclude=[])


def _reason(text, profiles):
    return profile_keyword_gate(text, profiles, (), NegationCfg()).reason


def test_role_exclude_reason_is_labeled():
    assert gate_skip_reason(_reason("Рекрутер на массовый подбор", {"hr": HR})) == "role_exclude: массов"


def test_no_keyword_reason_is_labeled():
    assert HH_NO_KEYWORDS_REASON == "в вакансии нет ключевых слов профиля"
    assert gate_skip_reason(_reason("Бухгалтер", {"hr": HR})) == HH_NO_KEYWORDS_REASON


def test_two_outcomes_are_distinguishable():
    r_mass = _reason("HR менеджер, mass hiring", {"hr": HR})
    r_nokey = _reason("Бухгалтер", {"hr": HR})
    assert gate_skip_reason(r_mass) != gate_skip_reason(r_nokey)


def test_reason_without_colon_does_not_crash():
    assert gate_skip_reason("role_exclude") == "role_exclude"


def test_hh_vacancy_passes_if_any_profile_passes():
    # HH-поиск общий на все резюме: вакансия проходит, если проходит хотя бы для одного профиля
    profiles = {"hr": HR, "pm": PM}
    gate = profile_keyword_gate("Project Manager в IT", profiles, (), NegationCfg())
    assert gate.passed and gate.profiles == ("pm",)
    # role_exclude одного профиля не режет вакансию, прошедшую по другому
    both = {"hr": HR, "pm2": SimpleNamespace(filter_keywords=["рекрут"], role_exclude=[])}
    gate = profile_keyword_gate("Рекрутер на массовый подбор", both, (), NegationCfg())
    assert gate.passed and gate.profiles == ("pm2",) and gate.excluded == {"hr": "массов"}


def test_profiles_without_keywords_pass_nothing():
    empty = SimpleNamespace(filter_keywords=[], role_exclude=[])
    gate = profile_keyword_gate("Рекрутер", {"a": empty, "b": None}, (), NegationCfg())
    assert not gate.passed
    assert gate_skip_reason(gate.reason) == HH_NO_KEYWORDS_REASON

"""HH-гейт: гранулярная причина среза (role_exclude vs нет HR-ключа).

Перескрин должен различать «правильно выкинули массовку» и «потеряли HR-роль»
(класс B: не схлопывать разные вердикты в один непрозрачный skip_reason).
"""
from part_hh.runner import gate_skip_reason
from part_tg_monitor.filtering import keyword_match

KEYWORDS = ["рекрут", "менеджер по подбору", "hr менеджер"]
ROLE_EXCLUDE = ["массов", "mass hiring"]


def test_role_exclude_reason_is_labeled():
    # keyword_match в HH-вызове получает role_exclude в слот stop_words
    _, _, reason = keyword_match("Рекрутер на массовый подбор", KEYWORDS, ROLE_EXCLUDE)
    assert gate_skip_reason(reason) == "role_exclude: массов"


def test_no_keyword_reason_is_labeled():
    _, _, reason = keyword_match("Project Manager в IT", KEYWORDS, ROLE_EXCLUDE)
    assert gate_skip_reason(reason) == "не HR-роль (нет ключа)"


def test_two_outcomes_are_distinguishable():
    # разные исходы среза дают разные skip_reason (не один и тот же вердикт)
    _, _, r_mass = keyword_match("HR менеджер, mass hiring", KEYWORDS, ROLE_EXCLUDE)
    _, _, r_nokey = keyword_match("Бухгалтер", KEYWORDS, ROLE_EXCLUDE)
    assert gate_skip_reason(r_mass) != gate_skip_reason(r_nokey)


def test_reason_without_colon_does_not_crash():
    assert gate_skip_reason("стоп-слово") == "role_exclude"

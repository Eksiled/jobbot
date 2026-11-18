"""#190 Ч1 (после #262): сохранённая манера попадает в промпт перефраза письма-конструктора; без неё — нейтральный блок."""
from unittest.mock import Mock

import pytest

from core import person_voice
from core.config import Config, Profile
from core.letter_manner import (
    Manner,
    manner_from_style,
    manner_rules,
    manner_to_dict,
    parse_answers,
    sample_stats,
)
from core.text_gen import TextGen, manner_block, neutral_block

VACANCY_RU = 'Ищем рекрутера в команду.\nУдалённо, опыт от 2 лет.\nTelegram: @hr_boss'
VACANCY_EN = 'We are hiring a technical recruiter. Fully remote. Experience from 2 years. Telegram: @hr_boss'
MARK = 'МАНЕРА КАНДИДАТА'


def _manner(**over):
    base = {'capitals': 'lower', 'emoji': 'none', 'paren_smiley': True, 'length': 'short', 'address': 'vy',
            'informality': 'light', 'gender': 'female'}
    return Manner(**{**base, **over})


def _style(manner=None, extra=None):
    stats = dict(sample_stats(['привет) как дела) ок', 'да) сделаю) сегодня']))
    return {'manner': {**manner_to_dict(manner or _manner()), 'stats': stats, 'updated_at': 'x'}, **(extra or {})}


class _Db:
    def __init__(self):
        self.kv = {}

    def get_meta(self, key):
        return self.kv.get(key)

    def set_meta(self, key, value):
        self.kv[key] = value


CV_RU = "Закрывал вакансии по бэкенду и дата-науке для продуктовых команд заказчиков.\nВёл подбор от брифа до выхода кандидата."


def _answer(prompt, **kwargs):
    """Заглушка нейросети: выбор строк → JSON, судья → ok, перефраз и название → текст."""
    if "выбрать из его резюме" in prompt:
        return '{"lines": [1], "score": 80, "adjacent": false, "groups": []}'
    if "проверяешь один абзац" in prompt:
        return '{"ok": true, "issues": []}'
    if "Назови название должности" in prompt:
        return '{"title": ""}'
    return "Закрывал вакансии по бэкенду для продуктовых команд."


def _prompt(method, vacancy, style=None):
    """Промпт перефраза (#262): манера — в нём, а не в письме целиком. `style` — голос человека (`core.person_voice`, #193)."""
    gen = TextGen.__new__(TextGen)
    gen.db = _Db()
    if style is not None:
        gen.db.kv[person_voice.KEY] = __import__('json').dumps({**style, 'version': 1})
    gen.generation_model = 'model'
    gen.fallback = None
    gen._call = Mock(side_effect=lambda model, prompt, max_tokens, **kw: _answer(prompt))
    getattr(gen, method)(vacancy, Profile(), cfg=Config(), cv_texts=[CV_RU])
    return next(c.args[1] for c in gen._call.call_args_list if "ФАКТ ИЗ РЕЗЮМЕ" in c.args[1])


METHODS = ['cover_letter', 'outreach']


@pytest.mark.parametrize('method', METHODS)
@pytest.mark.parametrize('vacancy', [VACANCY_RU, VACANCY_EN])
def test_no_manner_prompt_unchanged(method, vacancy):
    base = _prompt(method, vacancy)
    assert MARK not in base
    assert _prompt(method, vacancy, style={}) == base
    assert _prompt(method, vacancy, style={'extra_ban_phrases': []}) == base
    assert neutral_block(russian=vacancy is VACANCY_RU, with_closing=False) in base      # приветствие и завершение — код, в промпте их нет


@pytest.mark.parametrize('method', METHODS)
def test_manner_rules_in_prompt_ru(method):
    style = _style()
    manner, stats = manner_from_style(style)
    prompt = _prompt(method, VACANCY_RU, style=style)
    assert MARK in prompt
    for line in manner_rules(manner, stats, 'ru', edges=False).splitlines():
        assert line in prompt
    assert 'ТОН ПИСЬМА: нейтральный' not in prompt           # манера заменяет нейтральный блок
    assert 'всегда формальные' in prompt


@pytest.mark.parametrize('method', METHODS)
def test_manner_rules_in_prompt_en(method):
    style = _style()
    manner, stats = manner_from_style(style)
    prompt = _prompt(method, VACANCY_EN, style=style)
    for line in manner_rules(manner, stats, 'en', edges=False).splitlines():
        assert line in prompt


def test_cover_keeps_greeting_closing_but_outreach_has_no_closing():
    assert 'нейтрального приветствия' in manner_block(_style(), russian=True)
    assert 'нейтрального приветствия' not in manner_block(_style(), russian=True, with_closing=False)


@pytest.mark.parametrize('broken', [{'manner': 'x'}, {'manner': {'capitals': 'zzz'}}, {'manner': {}}])
def test_broken_manner_falls_back_to_neutral(broken):
    assert manner_block(broken, russian=True) == ''
    assert MARK not in _prompt('cover_letter', VACANCY_RU, style=broken)


def test_unknown_gender_gets_neutral_rule():
    block = manner_block(_style(_manner(gender=None)), russian=True)
    assert 'без форм рода' in block


def test_manner_from_style_cleans_stats_and_edges_flag():
    style = {'manner': {**manner_to_dict(_manner()), 'stats': {'emoji': 0.5, 'bad': 'x', 'flag': True}}}
    manner, stats = manner_from_style(style)
    assert stats == {'emoji': 0.5}
    assert manner_from_style({}) is None and manner_from_style(None) is None
    assert parse_answers({}) is None
    with_edges = manner_rules(manner, stats, 'ru')
    assert len(with_edges.splitlines()) == len(manner_rules(manner, stats, 'ru', edges=False).splitlines()) + 1


def test_broken_manner_warns_once(caplog):
    import logging

    import core.text_gen as text_gen
    text_gen._broken_manner_warned = False
    broken = {'manner': {'capitals': 'zzz'}}
    with caplog.at_level(logging.WARNING, logger='jobbot'):
        for _ in range(3):
            assert manner_block(broken, russian=True) == ''
    assert sum('manner is broken' in r.message for r in caplog.records) == 1


def test_letter_variant_manner_label():
    from core.text_gen import letter_variant
    with_manner = _style()
    assert letter_variant(with_manner) == 'builder'      # #262: одна метка для писем-конструктора
    assert letter_variant({}) == 'builder'
    assert letter_variant() == 'builder'

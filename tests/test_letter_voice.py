"""Letters use the saved manner or the neutral block (#195: the tone is gone); no hard-coded owner voice (K7b)."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

import core.text_gen as text_gen
from core.config import Config, Profile
from core.notify import Decision
from core.text_gen import TextGen, letter_variant, neutral_block, voice_block
from part_hh import runner

RU_VACANCY = 'Ищем специалиста в команду, удалённая работа, полная занятость.'
EN_VACANCY = 'We are hiring a specialist for our remote team, full time.'
OWNER_MARKERS = ('Узбекистан', 'рестрикт', 'ГОЛОС КАНДИДАТА', 'Буду рад', 'азербайджан')
NEUTRAL_RU = (
    "ТОН ПИСЬМА: нейтральный (тон кандидата не настроен).\n"
    "- Нейтральный деловой тон, без канцелярита и без эмодзи.\n"
    "- О кандидате пиши без форм с грамматическим родом: безличные конструкции и настоящее время "
    "(например «опыт: …», «результат: …», «в команде из N человек»); не используй прилагательные "
    "и глаголы прошедшего времени с родом о самом кандидате.\n"
    "- Начни письмо с нейтрального приветствия без имени на языке вакансии; сформулируй своими словами: "
    "нейтральное приветствие без имени\n"
    "- Закрытие — короткий нейтральный призыв к действию без грамматического рода, по смыслу: "
    "«Если профиль подходит, давайте созвонимся.» Сформулируй своими словами на языке письма.")


def _gen():
    gen = TextGen.__new__(TextGen)
    gen._draft = Mock(return_value='Draft')
    gen.fallback = None
    gen.recruiter_doubts = Mock(return_value=[])
    return gen


def _prompt(method, vacancy, profile):
    gen = _gen()
    getattr(gen, method)(vacancy, profile, cfg=Config())
    return gen._draft.call_args.args[0]


def test_letters_section_is_v2_and_ignores_legacy_keys():
    # С 16.11 (#185) секция `letters:` — модуль писем v2; старые ключи 50/50-эксперимента игнорируются.
    config = yaml.safe_load(Path('config/config.yaml').read_text(encoding='utf-8'))
    assert config['letters']['engine'] == 'legacy'
    loaded = Config.model_validate({**config, 'letters': {**config['letters'], 'variant_mode': 'voice', 'voice_share': 1}})
    assert not hasattr(loaded.letters, 'variant_mode') and not hasattr(loaded.letters, 'voice_share')
    assert loaded.voice == Config().voice


def test_neutral_block_is_unchanged_text():
    assert neutral_block(russian=True) == NEUTRAL_RU
    assert voice_block({}, russian=True) == NEUTRAL_RU
    assert voice_block(None, russian=True) == NEUTRAL_RU


@pytest.mark.parametrize('style', [{}, {'tone': {'formality': 'casual'}, 'approved_at': '2026-11-14'}])
@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
def test_without_manner_letters_are_neutral(method, style):
    # an old profile.style.tone is garbage now: it is neither read nor rewritten
    prompt = _prompt(method, RU_VACANCY, Profile(style=style))
    assert 'нейтральный (тон кандидата не настроен)' in prompt
    assert 'без грамматического рода' in prompt or 'без форм с грамматическим родом' in prompt
    assert 'ТОН КАНДИДАТА' not in prompt and 'МАНЕРА КАНДИДАТА' not in prompt
    for marker in OWNER_MARKERS:
        assert marker not in prompt


def test_neutral_closing_hint_follows_language():
    assert 'давайте созвонимся' in neutral_block(russian=True)
    english = neutral_block(russian=False)
    assert 'Happy to talk if my profile fits.' in english and 'родом' not in english
    assert 'Закрытие' not in neutral_block(russian=True, with_closing=False)


@pytest.mark.parametrize('vacancy,hint', [
    (RU_VACANCY, 'нейтральное приветствие без имени'),
    (EN_VACANCY, 'a neutral greeting without a name'),
])
def test_cover_opening_follows_language(vacancy, hint):
    prompt = _prompt('cover_letter', vacancy, Profile())
    assert 'Здравствуйте' not in prompt and 'Hello' not in prompt
    assert hint in prompt


def test_outreach_opening_does_not_force_neutral_greeting():
    assert 'нейтрального приветствия' not in neutral_block(russian=True, with_closing=False)


def test_no_owner_voice_in_module_constants():
    constants = [value for name, value in vars(text_gen).items() if name.isupper() and isinstance(value, str)]
    for marker in OWNER_MARKERS:
        assert not any(marker in value for value in constants), marker
    for name in ('VOICE_BLOCK', 'VOICE_VARIANT', 'LETTER_VARIANT', 'DEFAULT_COVER_CLOSING', 'pick_variant'):
        assert not hasattr(text_gen, name)
    for name in ('_STYLE_RULES', 'IC_FRAMING_RULE', 'LEAD_FRAMING_RULE'):
        value = getattr(text_gen, name)
        for word in ('C-level', 'закрытых ролей', 'вести найм', 'работал', 'закрывал', 'вывел', 'готов'):
            assert word not in value


def test_tone_is_removed():
    for name in ('tone_rules', 'profile_tone', 'letter_allowed_phrases', 'trial_vacancy'):
        assert not hasattr(text_gen, name)
    for method in ('infer_tone', 'trial_letters', 'check_style_sample', '_cover_with_tone'):
        assert not hasattr(TextGen, method)


def test_variant_label():
    assert letter_variant() == 'axes_neutral'
    assert letter_variant({}) == 'axes_neutral'
    assert letter_variant({'tone': {'formality': 'casual'}}) == 'axes_neutral'


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
def test_fallback_gets_the_same_call(method):
    gen = _gen()
    gen._draft.side_effect = RuntimeError('offline')
    gen.fallback = Mock()
    profile = Profile()
    if method == 'cover_letter':
        gen.fallback._cover_draft.return_value = 'Fallback'
        assert gen.cover_letter(RU_VACANCY, profile, cfg=Config()) == 'Fallback'
        assert 'tone' not in gen.fallback._cover_draft.call_args.kwargs
    else:
        gen.fallback.outreach_draft.return_value = text_gen.OutreachDraft('Fallback', [])
        assert gen.outreach(RU_VACANCY, profile, cfg=Config()) == 'Fallback'
        assert gen.fallback.outreach_draft.call_args.args[1] is profile
        assert 'tone' not in gen.fallback.outreach_draft.call_args.kwargs


def test_hh_persists_variant_without_showing_it(monkeypatch):
    monkeypatch.setattr(runner, 'profile_choices_for_vacancy', Mock(return_value=([('a', 'A')], 'a')))
    monkeypatch.setattr(runner, '_guard_cover', Mock(return_value=[]))
    monkeypatch.setattr(runner.style_gate, 'style_missing', Mock(return_value=False))
    monkeypatch.setattr(runner.style_gate, 'voice_of', Mock(return_value={}))
    nf = SimpleNamespace(send=AsyncMock(), confirm=AsyncMock(return_value=Decision('send', 'Draft')))
    db = SimpleNamespace(hh_get=Mock(return_value={}), hh_save_cover_draft=Mock(return_value=True), get_meta=Mock(return_value=None))
    ctx = SimpleNamespace(notifier=nf, db=db,
                          app=SimpleNamespace(cfg=Config(), profile_for=lambda key: Profile()),
                          textgen=SimpleNamespace(cover_letter=Mock(return_value='Draft')))
    asyncio.run(runner.run_apply_dialog(ctx, vac_id='1', url='url', title='Role',
                                        decide_card='', triage_card=None, include_decide=False, text='vacancy'))
    db.hh_save_cover_draft.assert_called_once_with('1', 'Draft', variant='axes_neutral', profile_key='a')
    assert 'variant' not in ctx.textgen.cover_letter.call_args.kwargs
    assert 'tone' not in ctx.textgen.cover_letter.call_args.kwargs
    header = nf.confirm.await_args.kwargs['header'].lower()
    assert 'tone' not in header and 'neutral' not in header

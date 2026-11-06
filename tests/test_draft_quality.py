from unittest.mock import Mock

import pytest

from core.config import Profile
from core.text_gen import OUTREACH_PROMPT, TextGen, cover_style_warning, strip_foreign_contacts


@pytest.mark.parametrize('phrase', [
    'а не только на бумаге', 'а не просто', 'а не на словах', 'то есть я',
    'то есть мы', 'это значит, что', 'иными словами', 'по сути я',
])
def test_fact_justification_warning(phrase):
    assert cover_style_warning(phrase.upper())


@pytest.mark.parametrize('text', [
    'Я изучил это на бумаге.', 'Мы просто построили команду.',
    'По сути проекта я отвечал за подбор.', 'Это означает результат.',
    'Потому что есть ячейка и мысль.',
])
def test_fact_justification_warning_does_not_match_unrelated_prose(text):
    assert not cover_style_warning(text)


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
def test_drafts_retry_once_and_normalize(method):
    gen = TextGen.__new__(TextGen)
    gen.generation_model = 'model'
    gen.fallback = None
    gen._call = Mock(side_effect=['Это значит, что опыт важен.', 'А не просто «опыт» — ещё; →'])
    assert getattr(gen, method)('vacancy', Profile()) == 'А не просто "опыт" - еще, /'
    assert gen._call.call_count == 2
    assert 'Предыдущий вариант' in gen._call.call_args_list[1].args[1]


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
def test_drafts_without_warning_do_not_retry(method):
    gen = TextGen.__new__(TextGen)
    gen.generation_model = 'model'
    gen.fallback = None
    gen._call = Mock(return_value='Опыт — подбор; ещё.')
    assert getattr(gen, method)('vacancy', Profile()) == 'Опыт - подбор, еще.'
    assert gen._call.call_count == 1


@pytest.mark.parametrize('method', ['cover_letter', 'outreach'])
def test_retry_failure_uses_normalized_fallback(method):
    gen = TextGen.__new__(TextGen)
    gen.generation_model = 'model'
    gen._call = Mock(side_effect=['по сути я', RuntimeError('unavailable')])
    gen.fallback = Mock()
    getattr(gen.fallback, method).return_value = 'Ёж — опыт;'
    assert getattr(gen, method)('vacancy', Profile()) == 'Еж - опыт,'
    getattr(gen.fallback, method).assert_called_once()


def test_outreach_prompt_requires_paragraphs():
    assert '2-3 коротких абзаца с пустой строкой' in OUTREACH_PROMPT


def test_strip_foreign_telegram_contacts_preserves_own_and_email():
    text = 'Пишите @viktor_safonov или t.me/foreign\nTelegram: @it_is_Eksi\nEmail: user@example.com'
    result = strip_foreign_contacts(text, 'https://t.me/it_is_Eksi')
    assert '@viktor_safonov' not in result and 't.me/foreign' not in result
    assert 'Telegram: @it_is_Eksi' in result and 'user@example.com' in result
    assert strip_foreign_contacts('t.me/IT_IS_EKSI', '@it_is_Eksi') == 't.me/IT_IS_EKSI'
    assert strip_foreign_contacts('@it_is_Eksi_extra', '@it_is_Eksi') == ''


def test_strip_foreign_telegram_drops_empty_signature():
    assert strip_foreign_contacts('Привет\nTelegram: @invented\nДо связи', None) == 'Привет\nДо связи'


def test_contact_label_does_not_cross_lines():
    assert strip_foreign_contacts('Telegram\n: @invented\nNext', None) == 'Telegram\n: \nNext'


def test_foreign_link_path_removed_own_path_and_email_preserved():
    text = 't.me/foreign/123 and https://t.me/own/456 user@example.com'
    assert strip_foreign_contacts(text, '@own') == ' and https://t.me/own/456 user@example.com'


@pytest.mark.parametrize('own', ['t.me/it_is_Eksi/123', '@it_is_Eksi (Viktor)', 'it_is_Eksi  '])
def test_noncanonical_own_telegram_preserves_signature(own):
    text = '@it_is_Eksi t.me/it_is_Eksi @foreign'
    assert strip_foreign_contacts(text, own) == '@it_is_Eksi t.me/it_is_Eksi '


@pytest.mark.parametrize('link, suffix', [
    ('t.me/foreign.', '.'), ('t.me/foreign/path.', '.'),
    ('t.me/foreign/path-', '-'), ('t.me/foreign/a.b-c/123', ''),
])
def test_foreign_link_preserves_sentence_punctuation(link, suffix):
    assert strip_foreign_contacts('contact ' + link, None) == 'contact ' + suffix


@pytest.mark.parametrize('fallback', [False, True])
def test_cover_letter_strips_foreign_contacts_on_both_paths(fallback):
    gen = TextGen.__new__(TextGen)
    gen._draft = Mock(side_effect=RuntimeError('unavailable') if fallback else None,
                      return_value='Telegram: @invented')
    gen.fallback = Mock() if fallback else None
    if fallback:
        gen.fallback.cover_letter.return_value = 'Telegram: @invented'
    assert gen.cover_letter('vacancy', Profile()) == ''


@pytest.mark.parametrize('fallback', [False, True])
def test_outreach_strips_foreign_contacts_on_both_paths(fallback):
    gen = TextGen.__new__(TextGen)
    gen._draft = Mock(side_effect=RuntimeError('unavailable') if fallback else None,
                      return_value='@invented @own')
    gen.fallback = Mock() if fallback else None
    if fallback:
        gen.fallback.outreach.return_value = '@invented @own'
    assert gen.outreach('vacancy', Profile(contacts={'telegram': '@own'})) == ' @own'

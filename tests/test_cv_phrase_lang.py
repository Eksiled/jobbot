import logging
from unittest.mock import Mock

import pytest

from core.config import Config, Profile
from core.text_gen import OutreachDraft, TextGen, localize_cv_phrase, outreach_cv_instruction


def generator(draft):
    gen = TextGen('ollama', 'generation', 'relevance')
    gen.recruiter_doubts = Mock(return_value=[])
    gen._draft = Mock(return_value=draft)
    return gen


@pytest.mark.parametrize(('has_cv', 'example', 'english'), [
    (True, 'Резюме во вложении', 'CV attached'),
    (False, 'Могу прислать резюме', 'happy to send my CV'),
])
def test_russian_prompt_and_draft(has_cv, example, english, caplog):
    gen = generator(f'Здравствуйте.\n\n{english}.')
    with caplog.at_level(logging.WARNING, logger='jobbot'):
        result = gen.outreach_draft('Вакансия рекрутера', Profile(), with_signature=False, has_cv=has_cv, cfg=Config())
    prompt = gen._draft.call_args.args[0]
    assert example in prompt
    assert english not in prompt
    assert example in result.text
    assert english not in result.text
    assert '[textgen] english CV phrase localized' in caplog.text


@pytest.mark.parametrize(('has_cv', 'example'), [
    (True, 'CV attached'), (False, 'happy to send my CV'),
])
def test_english_prompt_and_draft(has_cv, example):
    draft = f'Hello.\n\n{example}.'
    gen = generator(draft)
    result = gen.outreach_draft('Recruiter vacancy', Profile(), with_signature=False, has_cv=has_cv, cfg=Config())
    assert example in gen._draft.call_args.args[0]
    assert result.text == draft


@pytest.mark.parametrize(('text', 'russian', 'expected'), [
    ('Here is my CV attached.', True, 'Here is my резюме во вложении.'),
    ('Здравствуйте! CV ATTACHED.', True, 'Здравствуйте! Резюме во вложении.'),
    ('Здравствуйте, happy to send my CV.', True, 'Здравствуйте, могу прислать резюме.'),
    ('Happy to send my CV.', True, 'Могу прислать резюме.'),
    ('CV attached.', False, 'CV attached.'),
    ('xCV attached and CV attachedness', True, 'xCV attached and CV attachedness'),
    ('unhappy to send my CVx', True, 'unhappy to send my CVx'),
])
def test_localize_cv_phrase(text, russian, expected):
    assert localize_cv_phrase(text, russian) == expected


@pytest.mark.parametrize(('has_cv', 'russian', 'expected'), [
    (True, True, 'Резюме во вложении'),
    (False, True, 'Могу прислать резюме'),
    (True, False, 'CV attached'),
    (False, False, 'happy to send my CV'),
])
def test_outreach_cv_instruction(has_cv, russian, expected):
    assert expected in outreach_cv_instruction(has_cv, russian)


def test_fallback_localizes_cv_phrase():
    gen = generator('unused')
    gen._draft = Mock(side_effect=RuntimeError('unavailable'))
    gen.fallback = generator('Здравствуйте.\n\nCV attached.')
    gen.fallback.outreach_draft = Mock(return_value=OutreachDraft(text='Здравствуйте.\n\nCV attached.', doubts=[]))
    result = gen.outreach_draft('Вакансия рекрутера', Profile(), with_signature=False, has_cv=True, cfg=Config())
    assert result.text == 'Здравствуйте.\n\nРезюме во вложении.'


@pytest.mark.parametrize('fallback', [False, True])
def test_russian_draft_preserves_cv_code_phrase(monkeypatch, fallback):
    monkeypatch.setattr('core.text_gen.safe_phrases', lambda vacancy: ['CV attached'])
    gen = generator('Здравствуйте.')
    if fallback:
        gen._draft = Mock(side_effect=RuntimeError('unavailable'))
        gen.fallback = Mock()
        gen.fallback.outreach_draft.return_value = OutreachDraft(text='Здравствуйте.', doubts=[])

    result = gen.outreach_draft('Вакансия рекрутера', Profile(), with_signature=False, cfg=Config())

    assert 'CV attached' in result.text

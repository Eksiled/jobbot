import pytest

from core.config import Profile
from core.text_gen import _finalize_contacts, strip_foreign_contacts


def test_finalize_contacts_can_omit_signature():
    profile = Profile(contacts={'telegram': '@own', 'email': 'own@example.com'})
    text = 'Body\nTelegram: @invented\nEmail: fake@example.com'
    assert _finalize_contacts(text, profile, with_signature=False) == 'Body'
    assert _finalize_contacts(text, profile, with_signature=True) == (
        'Body\n\nTelegram: @own\nEmail: own@example.com')


@pytest.mark.parametrize('text', [
    'Не слова, а дела.', 'Not only hiring, but also training.',
    'А не просто подбор.', 'А не только на бумаге.', 'А не на словах.',
])
def test_gap_warning_ignores_contrast(text):
    from core.text_gen import cover_gap_warning
    assert not cover_gap_warning(text)


@pytest.mark.parametrize('text', [
    'нет опыта', 'наверстаю', 'no experience', "don't have experience",
    'catch up', 'ramp up', 'то есть я', 'то есть мы', 'это значит, что',
    'иными словами', 'по сути я',
])
def test_gap_warning_detects_gaps_and_justification(text):
    from core.text_gen import cover_gap_warning
    assert cover_gap_warning(text.upper())


def test_strip_foreign_telegram_contacts_preserves_own_and_email():
    text = 'Пишите @ivan_primerov или t.me/foreign\nTelegram: @Cand_Example\nEmail: user@example.com'
    result = strip_foreign_contacts(text, 'https://t.me/Cand_Example')
    assert '@ivan_primerov' not in result and 't.me/foreign' not in result
    assert 'Telegram: @Cand_Example' in result and 'user@example.com' in result
    assert strip_foreign_contacts('t.me/CAND_EXAMPLE', '@Cand_Example') == 't.me/CAND_EXAMPLE'
    assert strip_foreign_contacts('@Cand_Example_extra', '@Cand_Example') == ''


def test_strip_foreign_telegram_drops_empty_signature():
    assert strip_foreign_contacts('Привет\nTelegram: @invented\nДо связи', None) == 'Привет\nДо связи'


def test_contact_label_does_not_cross_lines():
    assert strip_foreign_contacts('Telegram\n: @invented\nNext', None) == 'Telegram\n: \nNext'


def test_foreign_link_path_removed_own_path_and_email_preserved():
    text = 't.me/foreign/123 and https://t.me/own/456 user@example.com'
    assert strip_foreign_contacts(text, '@own') == ' and https://t.me/own/456 user@example.com'


@pytest.mark.parametrize('own', ['t.me/Cand_Example/123', '@Cand_Example (Ivan)', 'Cand_Example  '])
def test_noncanonical_own_telegram_preserves_signature(own):
    text = '@Cand_Example t.me/Cand_Example @foreign'
    assert strip_foreign_contacts(text, own) == '@Cand_Example t.me/Cand_Example '


@pytest.mark.parametrize('link, suffix', [
    ('t.me/foreign.', '.'), ('t.me/foreign/path.', '.'),
    ('t.me/foreign/path-', '-'), ('t.me/foreign/a.b-c/123', ''),
])
def test_foreign_link_preserves_sentence_punctuation(link, suffix):
    assert strip_foreign_contacts('contact ' + link, None) == 'contact ' + suffix

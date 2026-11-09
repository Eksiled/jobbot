import pytest

from core.code_phrase import (
    CodePhrase,
    confirm_lines,
    find_code_phrases,
    has_phrase,
    insert_phrase,
    phrase_keys,
    safe_phrases,
)
from core.text_norm import normalize_typography


@pytest.mark.parametrize('quote', ['«{}»', '"{}"', '“{}”', "'{}'"])
def test_sentence_punctuation_inside_quotes(quote):
    text = 'В сопроводительном укажите ' + quote.format('Hello! World. Again? Yes')
    assert find_code_phrases(text) == [CodePhrase('Hello! World. Again? Yes', True, '')]


@pytest.mark.parametrize('verb', ['напишите', 'укажите', 'добавьте', 'начните',
                                  'вставьте', 'упомяните', 'ответьте'])
def test_russian_reference_before_every_verb(verb):
    assert find_code_phrases(f'В сопроводительном письме {verb} «банан»') == [
        CodePhrase('банан', True, '')]
    assert find_code_phrases(f'{verb.capitalize()} нам: банан') == []


def test_all_quoted_phrases_are_classified_individually():
    assert find_code_phrases('В сопроводительном укажите «банан» и «@hr» и «киви»') == [
        CodePhrase('банан', True, ''), CodePhrase('@hr', False, 'контакт'),
        CodePhrase('киви', True, '')]
    assert find_code_phrases('В отклике укажите «банан» и «@hr» и «киви»') == [
        CodePhrase('банан', True, ''), CodePhrase('киви', True, '')]


def test_phrase_keys_format():
    vacancy = 'В отклике укажите «банан»'
    assert phrase_keys('банан', vacancy) == (
        '🔑 Кодовая фраза работодателя: «банан» — вставлена дословно\n\n')
    assert phrase_keys('другое', vacancy) == ''


@pytest.mark.parametrize(
    ("vacancy", "phrase"),
    [
        ("Напишите в письме «Хочу в команду»", "Хочу в команду"),
        ("В сопроводительном письме укажите кодовое слово «банан»", "банан"),
        ("Please include the word 'pineapple' in your cover letter", "pineapple"),
    ],
)
def test_extracts_safe_phrases(vacancy, phrase):
    assert find_code_phrases(vacancy) == [CodePhrase(phrase, True, "")]


@pytest.mark.parametrize(
    ("phrase", "reason"),
    [
        ("Перейдите t.me/example", "ссылка"),
        ("Пишите user@example.com", "контакт"),
        ("Позвоните +7 (999) 123-45-67", "телефон"),
        ("слово " * 13, "длинная"),
        ("а" * 81, "длинная"),
        ("первая строка\nвторая строка", "многострочная"),
        ("Напишите @имя", "контакт"),
    ],
)
def test_unsafe_phrases(phrase, reason):
    result = find_code_phrases(f'Напишите в сопроводительном «{phrase}»')
    assert result == [CodePhrase(phrase.strip(), False, reason)]


@pytest.mark.parametrize(
    ("vacancy", "expected"),
    [
        ("Напишите в личные сообщения: @hr_anna", []),
        ("Ответьте в отклике: https://t.me/x", []),
        ("В сопроводительном укажите: @hr_anna", [CodePhrase("@hr_anna", False, "контакт")]),
        ("In your cover letter mention: www.example.com", [CodePhrase("www.example.com", False, "ссылка")]),
        ("Напишите в отклике: Хочу в команду", [CodePhrase("Хочу в команду", False, "без кавычек")]),
    ],
)
def test_unsafe_phrases_require_cover_letter_reference(vacancy, expected):
    assert find_code_phrases(vacancy) == expected


def test_skipped_unsafe_phrase_does_not_block_later_cover_letter_reference():
    text = "Напишите в сообщении: @hr_anna\nВ сопроводительном укажите: @hr_anna"
    assert find_code_phrases(text) == [CodePhrase("@hr_anna", False, "контакт")]


@pytest.mark.parametrize(('vacancy', 'phrase'), [
    ('Обязательно напишите в сопроводительном: Есть опыт в транспорте', 'Есть опыт в транспорте'),
    ('Начните письмо со слов: Я люблю рекрутинг', 'Я люблю рекрутинг'),
    ('В отклике укажите: ожидания по зарплате', 'ожидания по зарплате'),
    ('Start your cover letter with: Hello team.', 'Hello team'),
])
def test_unquoted_phrases_require_manual_review(vacancy, phrase):
    assert find_code_phrases(vacancy) == [CodePhrase(phrase, False, 'без кавычек')]
    assert safe_phrases(vacancy) == []
    assert confirm_lines(phrase, vacancy) == ([], [
        f'возможна кодовая фраза (без кавычек): «{phrase}» — проверь и впиши вручную, если нужно'])


@pytest.mark.parametrize("text", ["", "Сопроводительное письмо", "Не напишитеслово в письме: банан", "Напишите нам: банан"])
def test_no_trigger(text):
    assert find_code_phrases(text) == []


def test_order_and_casefold_deduplication():
    text = 'Напишите в письме «Банан». Укажите в отклике «банан». Напишите в письме «Груша».'
    assert find_code_phrases(text) == [CodePhrase("Банан", True, ""), CodePhrase("Груша", True, "")]


@pytest.mark.parametrize('text', [
    'Write a cover letter - it matters',
    'Напишите отклик - рассмотрим вашу кандидатуру',
    'Please mention in your application - Banana',
    'Добавьте в отклик — Готов работать',
])
def test_unquoted_dash_is_not_a_delimiter(text):
    assert find_code_phrases(text) == []


@pytest.mark.parametrize('dash', [' - ', ' — ', ' – '])
def test_dash_before_quoted_phrase(dash):
    assert find_code_phrases(f'Write a cover letter{dash}our team values "ownership"') == []
    assert find_code_phrases(f'Начните письмо со слов{dash}«Я люблю рекрутинг»') == [
        CodePhrase('Я люблю рекрутинг', True, '')]


def test_safe_duplicate_replaces_unsafe_in_place():
    text = ('В отклике укажите: банан. В отклике укажите «груша». '
            'В отклике укажите «БАНАН».')
    assert find_code_phrases(text) == [
        CodePhrase('БАНАН', True, ''), CodePhrase('груша', True, '')]
    assert find_code_phrases('В отклике укажите: банан. В отклике укажите «банан».') == [
        CodePhrase('банан', True, '')]


def test_has_phrase_normalizes_case_yo_quotes_and_whitespace():
    assert has_phrase('Текст «ЕСТЬ\n  ОПЫТ» здесь', 'есть опыт')
    assert has_phrase('«Ёж в команде»', 'еж в команде')
    assert not has_phrase('банановый', 'банан')
    assert not has_phrase('любой текст', '')


def test_insert_after_greeting_preserves_paragraphs_and_is_idempotent():
    letter = 'Здравствуйте!\n\nРасскажу о себе.'
    result = insert_phrase(letter, 'Есть опыт')
    assert result == 'Здравствуйте!\n\nЕсть опыт\n\nРасскажу о себе.'
    assert insert_phrase(result, 'Есть опыт') == result


def test_insert_without_greeting_and_with_simple_greeting():
    assert insert_phrase('Расскажу о себе.', 'Банан') == 'Банан\nРасскажу о себе.'
    assert insert_phrase('Hello!\nMy experience', 'Banana') == 'Hello!\nBanana\nMy experience'


@pytest.mark.parametrize('text', [
    'Напишите в личные сообщения: @hr', 'Напишите в личку: @hr',
    'Напишите в Telegram: @hr', 'Напишите на почту: hr@example.com',
    'Start your message with: Banana',
])
def test_contact_and_message_instructions_are_not_code_phrases(text):
    assert find_code_phrases(text) == []


def test_confirm_lines_and_safe_phrases():
    text = ('В отклике укажите «банан». Напишите в письме «груша». '
            'В сопроводительном укажите «@hr».')
    assert safe_phrases(text) == ['банан', 'груша']
    keys, warns = confirm_lines('Здравствуйте! банан', text)
    assert keys == ['🔑 Кодовая фраза работодателя: «банан» — вставлена дословно']
    assert warns == [
        'кодовая фраза не вставлена (нет в письме): «груша» — впиши вручную, если нужно',
        'кодовая фраза не вставлена (контакт): «@hr» — впиши вручную, если нужно',
    ]
    _, warns = confirm_lines('', 'В сопроводительном укажите «' + 'а' * 81 + '»')
    assert '«' + 'а' * 80 + '…»' in warns[0]


def test_has_phrase_after_typography_normalization():
    phrase = 'Ёж «в команде» — готов'
    assert has_phrase(normalize_typography('Здравствуйте! ' + phrase), phrase)

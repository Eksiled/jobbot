import json

from scripts.legacy_letters_eval import bare_ending, best_profile_key, line_report


def test_best_profile_key_prefers_top_score_known_profile():
    scores = json.dumps({'lead': {'score': 40}, 'senior_ta': {'score': 80}, 'ghost': {'score': 99}})
    assert best_profile_key(scores, {'lead': 1, 'senior_ta': 2}) == 'senior_ta'
    assert best_profile_key(None, {'lead': 1, 'senior_ta': 2}) == 'lead'
    assert best_profile_key('не json', {'x': 1}) == 'x'


def test_bare_ending_ignores_signature():
    assert bare_ending('Опыт 6 лет.\n\nCV attached.\n\nTelegram: @x')
    assert not bare_ending('Опыт 6 лет.\n\nCV attached, happy to jump on a call.\n\nTelegram: @x')


def test_line_report_marks_lines():
    letter = 'Здравствуйте.\n\nРассматриваю удалённую работу.\nНахожусь в Ереване.\nОт 150 000 ₽/мес'
    rep = line_report(letter, 'Ищем рекрутера. Укажите зарплатные ожидания.')
    assert rep['format'] and rep['city'] and rep['salary']

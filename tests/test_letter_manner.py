from dataclasses import replace

from core.letter_manner import (
    QUESTIONS,
    Manner,
    ai_like_flags,
    ai_reject_text,
    infer_gender,
    manner_from_dict,
    manner_rules,
    manner_to_dict,
    parse_answers,
    sample_stats,
)

ANSWERS = {"capitals": "upper", "emoji": "none", "paren_smiley": "no", "length": "short",
           "address": "vy", "informality": "light"}


def _manner(**kw):
    return replace(parse_answers(ANSWERS), **kw)


def test_questions_shape():
    assert 5 <= len(QUESTIONS) <= 7
    assert len({q.id for q in QUESTIONS}) == len(QUESTIONS)
    assert all(q.text and len(q.options) >= 2 for q in QUESTIONS)


def test_parse_answers_ok_and_incomplete():
    manner = parse_answers(ANSWERS)
    assert manner == Manner("upper", "none", False, "short", "vy", "light", None)
    assert parse_answers({**ANSWERS, "paren_smiley": "yes"}).paren_smiley is True
    assert parse_answers({k: v for k, v in ANSWERS.items() if k != "length"}) is None
    assert parse_answers({**ANSWERS, "length": "huge"}) is None
    assert parse_answers(None) is None


def test_dict_roundtrip_and_strictness():
    manner = _manner(gender="female")
    assert manner_from_dict(manner_to_dict(manner)) == manner
    assert manner_from_dict({**manner_to_dict(manner), "extra": 1, "stats": {}}) == manner
    assert manner_from_dict({**manner_to_dict(manner), "paren_smiley": "yes"}) is None
    assert manner_from_dict({**manner_to_dict(manner), "gender": "x"}) is None
    assert manner_from_dict(None) is None


def test_sample_stats_empty():
    assert sample_stats([]) == {}
    assert sample_stats(["", "  "]) == {}


def test_sample_stats_basic():
    text = "привет. Смотрите, я написал что нужно)\nСпасибо - до связи... Ок!"
    stats = sample_stats([text])
    assert stats["phrases"] == 4
    assert stats["capital_start"] == 0.75         # «Смотрите», «Спасибо», «Ок» против «привет»
    assert stats["paren_end"] == 0.25
    assert stats["hyphen_dash"] == 0.25 and stats["long_dash"] == 0
    assert stats["ellipsis"] == 0.25 and stats["exclaim"] == 0.25
    assert stats["comma_chto"] == 0.0              # «что» без запятой


def test_sample_stats_emoji_dash_comma():
    stats = sample_stats(["Решил, что подходит 😀. Сказал — сделаю, чтобы вышло."])
    assert stats["emoji"] == 0.5 and stats["long_dash"] == 0.5
    assert stats["comma_chto"] == 1.0


def test_sample_stats_chto_at_phrase_start_is_not_evidence():
    assert "comma_chto" not in sample_stats(["Что делать? Чтобы вышло лучше."])


def test_ai_flags_human_text_clean():
    assert ai_like_flags("привет) вчера глянул вакансию, вроде норм. напишу в пятницу") == []
    assert ai_like_flags("") == []


def test_ai_flags_detect_patterns():
    codes = {f.code for f in ai_like_flags("Я — не просто рекрутер, а партнёр. Меня зовут Иван. В рамках работы осуществлял найм.")}
    assert {"dash", "contrast", "template_open", "bureaucratese"} <= codes
    assert ai_reject_text(ai_like_flags("Я — тут.")).startswith("Этот текст похож на написанный нейросетью")


def test_ai_flags_perfect_punctuation_only_for_long_text():
    long = " ".join(["Мы обсудили задачи команды и распределили зоны ответственности между участниками встречи."] * 5)
    assert any(f.code == "perfect_punct" for f in ai_like_flags(long))
    assert not any(f.code == "perfect_punct" for f in ai_like_flags("Мы обсудили задачи. Всё хорошо. Ждём ответа."))
    assert not any(f.code == "perfect_punct" for f in ai_like_flags(long + " ок)"))
    assert not any(f.code == "perfect_punct" for f in ai_like_flags(long.replace("Мы обсудили", "мы обсудили", 1)))


def test_ai_flags_bureaucratese_is_configurable_and_word_bound():
    assert ai_like_flags("данной вакансии нет", bureaucratese=()) == []
    assert not any(f.code == "bureaucratese" for f in ai_like_flags("Это неявляюсь тест"))


def test_infer_gender():
    assert infer_gender(["Вчера я сделал отчёт"]) == "male"
    assert infer_gender(["я уже закрыла вакансию"]) == "female"
    assert infer_gender(["Я рада знакомству"]) == "female"
    assert infer_gender(["я был в отпуске", "я сделала задачу"]) is None      # конфликт
    assert infer_gender(["I did the job, I was there"]) is None
    assert infer_gender(["я сделал(а) отчёт"]) is None                       # «(а)» — не род
    assert infer_gender(["она сделала отчёт, мы сделали"]) is None
    assert infer_gender([]) is None


def test_manner_rules_ru_core_and_length():
    stats = sample_stats(["Привет. Смотрите, это вариант. Пишите, если что."])
    text = manner_rules(_manner(), stats, "ru")
    lines = text.splitlines()
    assert 3 <= len(lines) <= 6 and all(line.startswith("- ") for line in lines)
    assert "формальные" in lines[0]
    assert "на «вы»" in text
    assert "О себе без форм рода" in text


def test_manner_rules_gender_and_language():
    assert "мужской род" in manner_rules(_manner(gender="male"), {}, "ru")
    en = manner_rules(_manner(gender="male"), {}, "en")
    assert "formal" in en and "мужской" not in en and "на «вы»" not in en


def test_manner_rules_never_quote_samples():
    secret = "уникальнаяфразаобразца"
    stats = sample_stats([f"{secret} и ещё слова. Второе предложение здесь. Третье тоже."])
    assert secret not in manner_rules(_manner(), stats, "ru")


def test_manner_rules_punctuation_from_stats():
    stats = {"phrases": 5.0, "long_dash": 0.0, "hyphen_dash": 0.4, "ellipsis": 0.0, "exclaim": 0.0,
             "period_end": 0.1, "comma_chto": 1.0}
    text = manner_rules(_manner(), stats, "ru")
    assert "« - »" in text and "запятая перед «что/чтобы» обязательна" in text
    assert len(text.splitlines()) <= 6


def test_manner_rules_mixed_capitals_use_stats():
    base = _manner(capitals="mixed")
    assert "Каждая фраза с заглавной" in manner_rules(base, {"capital_start": 0.9}, "ru")
    assert "с маленькой буквы" in manner_rules(base, {"capital_start": 0.1}, "ru")
    assert "не обязательны" in manner_rules(base, {}, "ru")


def test_manner_rules_paren_and_emoji():
    text = manner_rules(_manner(paren_smiley=True, emoji="rare"), {}, "ru")
    assert "«)»" in text and "не в приветствии" in text and "не больше одного" in text

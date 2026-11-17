from dataclasses import replace
from types import SimpleNamespace

from core.letter_manner import (
    QUESTIONS,
    Manner,
    ai_like_flags,
    ai_reject_text,
    infer_gender,
    is_ai_like,
    manner_from_dict,
    manner_rules,
    manner_to_dict,
    parse_answers,
    sample_stats,
)

CFG = SimpleNamespace(bureaucratese=["в рамках", "осуществлял", "данной вакансии", "являюсь"], manner_ai_min_flags=2,
                      manner_perfect_min_chars=200, manner_perfect_min_words=40)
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
    assert ai_like_flags("привет) вчера глянул вакансию, вроде норм. напишу в пятницу", CFG) == []
    assert ai_like_flags("", CFG) == []


def test_ai_flags_detect_patterns():
    flags = ai_like_flags("Я — не просто рекрутер, а партнёр. Меня зовут Иван. В рамках работы осуществлял найм.", CFG)
    assert {"dash", "contrast", "template_open", "bureaucratese"} <= {f.code for f in flags}
    assert is_ai_like(flags, CFG)
    assert ai_reject_text(flags).startswith("Этот текст похож на написанный нейросетью")


def test_single_flag_does_not_reject_live_text():
    flags = ai_like_flags("не знаю, а вы как думаете? созвонимся завтра", CFG)
    assert [f.code for f in flags] == ["contrast"] and not is_ai_like(flags, CFG)
    assert is_ai_like(flags, SimpleNamespace(manner_ai_min_flags=1))
    assert not is_ai_like([], CFG)


def test_min_flags_counts_distinct_codes():
    from core.letter_flags import Flag
    twice = [Flag("dash", "x", "—"), Flag("dash", "x", "–")]
    assert not is_ai_like(twice, CFG)


def test_ai_flags_perfect_punctuation_thresholds_from_cfg():
    long = " ".join(["Мы обсудили задачи команды и распределили зоны ответственности между участниками встречи."] * 5)
    assert any(f.code == "perfect_punct" for f in ai_like_flags(long, CFG))
    assert not any(f.code == "perfect_punct" for f in ai_like_flags("Мы обсудили задачи. Всё хорошо. Ждём ответа.", CFG))
    assert not any(f.code == "perfect_punct" for f in ai_like_flags(long + " ок)", CFG))
    assert not any(f.code == "perfect_punct" for f in ai_like_flags(long.replace("Мы обсудили", "мы обсудили", 1), CFG))
    strict = SimpleNamespace(manner_perfect_min_chars=10_000, manner_perfect_min_words=40)
    assert not any(f.code == "perfect_punct" for f in ai_like_flags(long, strict))
    assert not any(f.code == "perfect_punct" for f in ai_like_flags(long, None))        # no keys: check is off


def test_ai_flags_bureaucratese_from_cfg_and_word_bound():
    assert ai_like_flags("данной вакансии нет", SimpleNamespace(bureaucratese=[])) == []
    assert ai_like_flags("данной вакансии нет") == []
    assert not any(f.code == "bureaucratese" for f in ai_like_flags("Это неявляюсь тест", CFG))


def test_infer_gender():
    assert infer_gender(["Вчера я сделал отчёт"]) == "male"
    assert infer_gender(["я уже закрыла вакансию"]) == "female"
    assert infer_gender(["я был в отпуске", "я сделала задачу"]) is None      # конфликт
    assert infer_gender(["I did the job, I was there"]) is None
    assert infer_gender(["я сделал(а) отчёт"]) is None                       # «(а)» — не род
    assert infer_gender(["она сделала отчёт, мы сделали"]) is None
    assert infer_gender([]) is None


def test_infer_gender_only_verbs():
    assert infer_gender(["Я рада знакомству", "я готов к работе"]) is None    # прилагательные — не признак
    assert infer_gender(["я угол", "я стол", "я зал", "я вокзал"]) is None   # существительные на -л
    assert infer_gender(["я пришёл утром"]) == "male"


def test_comma_chto_ignores_compound_conjunctions():
    stats = sample_stats(["Я ушёл, потому что устал. Работаю так, чтобы успеть. Сказал, что придёт."])
    assert stats["comma_chto"] == 1.0
    no_comma = sample_stats(["Я ушёл потому что устал. Сделал это для того чтобы успеть, так что норм."])
    assert "comma_chto" not in no_comma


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


def test_paren_question_text_uses_numbers_of_samples():
    from core.letter_manner import paren_counts, paren_question_text
    samples = ["привет)\nкак дела", "ок)"]
    assert paren_counts(samples) == (2, 3)
    assert paren_question_text(samples) == "В твоих сообщениях «)» в конце 2 из 3 фраз — ставить в письмах?"
    assert "2 of 3" in paren_question_text(samples, "en")
    assert paren_question_text(["всё хорошо, спасибо (за помощь) вам"]) is None      # скобка внутри фразы — не смайлик

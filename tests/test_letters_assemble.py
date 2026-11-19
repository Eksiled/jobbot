"""#185 S1: куски письма, сборка кодом, проверки кодом (core/letter_pieces, letter_assemble, letter_checks) и LettersCfg."""
from datetime import datetime

import pytest
from pydantic import ValidationError

from core.config import Config, LettersCfg, Profile, load_cfg
from core.letter_assemble import assemble, contact_line, format_line, greeting, pick_closing
from core.letter_checks import check_letter, gendered_forms, profile_numbers
from core.letter_pieces import (
    Letter,
    Piece,
    letter_from_json,
    letter_length,
    letter_to_json,
    render,
)

CFG = LettersCfg()
RU_VACANCY = "Ищем рекрутера в команду финтех-стартапа, удалённо. Работа с подбором технических специалистов."
EN_VACANCY = "We are hiring a technical recruiter for a fintech startup. Remote work, full cycle hiring of engineers."
PROFILE = Profile(
    headline="Recruitment Lead", summary="Закрыл 86% вакансий за квартал, команда из 5 человек",
    metrics=["Сократил время подбора на 10%", "Опыт 6 лет"],
    experience=[{"company": "X", "period": "2018 — 2020", "highlights": ["Нанял 40 человек"]}],
    scoring={"salary_expectations": [{"amount": 3000, "currency": "USD", "period": "month"}]},
    relevant_examples=["Recruiter 777"])
NUMS = profile_numbers(PROFILE)


def letter(*parts, language="ru", platform="hh"):
    return Letter(tuple(Piece(k, t, a) for k, t, a in parts), language, platform)


def issues(l, vacancy=RU_VACANCY, **kw):
    args = dict(vacancy_text=vacancy, profile_numbers=NUMS, prior_same_company=[], gender="male", extra_ban=[], cfg=CFG)
    args.update(kw)
    return check_letter(l, **args)


def codes(found):
    return {i.code for i in found}


# ---------- letter_pieces ----------
def test_render_paragraphs_and_skips_empty():
    l = letter(("greeting", "Добрый день", "code"), ("hook", "  ", "llm"), ("why_me", "Текст", "llm"), ("closing", "", "code"))
    assert render(l) == "Добрый день\n\nТекст"


def test_letter_length_ignores_newlines_600_boundary():
    text = "а" * 300 + "\n\n" + "б" * 300
    assert letter_length(text) == 600 and len(text) == 602
    assert letter_length("a\r\nb\n") == 2 and letter_length("") == 0


def test_json_roundtrip_and_bad_input():
    l = letter(("greeting", "Hey", "code"), ("hook", "x", "llm"), language="en", platform="tg")
    assert letter_from_json(letter_to_json(l)) == l
    for bad in (None, "", "{", "[]", '{"language":"de","platform":"hh","pieces":[]}',
                '{"language":"ru","platform":"hh","pieces":[{"kind":"zzz","text":"a","author":"llm"}]}',
                '{"language":"ru","platform":"hh","pieces":[{"kind":"hook","text":"a"}]}'):
        assert letter_from_json(bad) is None


# ---------- greeting ----------
@pytest.mark.parametrize("hour,expected", [
    (0, "Добрый вечер"), (4, "Добрый вечер"), (5, "Доброе утро"), (11, "Доброе утро"), (12, "Добрый день"),
    (17, "Добрый день"), (18, "Добрый вечер"), (23, "Добрый вечер")])
def test_greeting_ru_boundaries_inclusive_at_start(hour, expected):
    assert greeting(datetime(2026, 11, 16, hour, 30), "ru", CFG) == expected


def test_greeting_en_and_custom_hours():
    assert greeting(datetime(2026, 11, 16, 3), "en", CFG) == "Hey"
    cfg = LettersCfg(greeting={"hours": {"morning": 6, "day": 10, "evening": 20}})
    assert greeting(datetime(2026, 11, 16, 9), "ru", cfg) == "Доброе утро"
    assert greeting(datetime(2026, 11, 16, 10), "ru", cfg) == "Добрый день"


def test_greeting_bad_hours_and_ru_fall_back_to_defaults(caplog):
    cfg = LettersCfg(greeting={"hours": {"morning": 12, "day": 5, "evening": 18}, "ru": {"morning": "Привет"}})
    assert cfg.greeting.hours == {"morning": 5, "day": 12, "evening": 18}
    assert cfg.greeting.ru["evening"] == "Добрый вечер"
    assert "Invalid letters.greeting" in caplog.text
    assert greeting(datetime(2026, 11, 16, 20), "ru", cfg) == "Добрый вечер"  # без KeyError


# ---------- closing ----------
def test_pick_closing_stable_by_key_and_from_set():
    first = pick_closing("tg", "ru", "sha-1", CFG)
    assert first in CFG.closings["tg"]["ru"]
    assert all(pick_closing("tg", "ru", "sha-1", CFG) == first for _ in range(5))
    picked = {pick_closing("tg", "ru", f"k{i}", CFG, "male") for i in range(80)}
    assert picked == set(CFG.closings["tg"]["ru"])  # ротация по ключам покрывает весь набор


def test_pick_closing_platform_and_language_sets():
    assert pick_closing("hh", "en", "k", CFG) in CFG.closings["hh"]["en"]
    assert pick_closing("hh", "ru", "k", CFG) in CFG.closings["hh"]["ru"]
    assert "Актуально?" not in {pick_closing("hh", "ru", f"k{i}", CFG) for i in range(40)}  # «Актуально?» — только TG


def test_pick_closing_missing_set_is_empty():
    assert pick_closing("tg", "ru", "k", LettersCfg(closings={"hh": {"ru": ["x"]}})) == ""


# ---------- contact ----------
def test_contact_line_not_in_telegram():
    contacts = {"telegram": "@user", "email": "a@b.c"}
    assert contact_line("tg", contacts) is None
    assert contact_line("hh", contacts) == "@user"
    assert contact_line("hh", {"telegram": " ", "email": "a@b.c"}) == "a@b.c"
    assert contact_line("hh", {}) is None


# ---------- format ----------
def test_format_line_only_when_asked():
    scoring = {"format_preference": ["remote_only"], "location_country": "Грузия"}
    assert format_line(False, False, scoring) is None
    assert format_line(True, False, scoring) == "Формат работы: только удалённо."
    assert format_line(False, True, scoring) == "Нахожусь: Грузия."
    assert format_line(True, True, scoring) == "Формат работы: только удалённо. Нахожусь: Грузия."


def test_format_line_without_both_template_keeps_both_values():
    cfg = LettersCfg(format_templates={"ru": {"format": "Формат: {format}.", "location": "Локация: {location}."}})
    scoring = {"format_preference": ["remote_only"], "location_country": "Грузия"}
    assert format_line(True, True, scoring, cfg=cfg) == "Формат: только удалённо. Локация: Грузия."


def test_format_line_en_and_no_salary_and_no_invention():
    scoring = {"format_preference": ["remote_only"], "location_country": "Georgia", "salary_expectations": {"min": 5000}}
    line = format_line(True, True, scoring, language="en")
    assert line == "Work format: remote only. Based in: Georgia."
    assert "5000" not in line
    assert format_line(True, True, {}) is None              # в профиле нет — не додумываем
    assert format_line(True, False, {"format_preference": ["any"]}) is None


# ---------- assemble ----------
def build(**over):
    kw = dict(platform="hh", language="ru",
              llm_parts={"hook": "Зацепка.", "why_me": "Почему я.", "answers": "Ответ.", "greeting": "ПРИВЕТ-ЛЛМ"},
              code_phrases=["Кодовая фраза"], now_local=datetime(2026, 11, 16, 13), closing_key="k",
              contacts={"telegram": "@user"}, asks_format=True, asks_location=False,
              profile_scoring={"format_preference": ["remote_only"]}, cfg=CFG)
    kw.update(over)
    return assemble(**kw)


def test_assemble_order_and_authors():
    l = build()
    assert [p.kind for p in l.pieces] == ["greeting", "code_phrase", "answers", "hook", "why_me", "format", "closing", "contact"]
    assert {p.kind for p in l.pieces if p.author == "llm"} == {"answers", "hook", "why_me"}
    assert l.pieces[0].text == "Добрый день"                 # приветствие пишет код, не LLM
    assert "ПРИВЕТ-ЛЛМ" not in render(l)


def test_assemble_tg_has_no_contact_and_skips_empty():
    l = build(platform="tg", llm_parts={"hook": "  ", "why_me": "Я"}, code_phrases=[], asks_format=False)
    assert [p.kind for p in l.pieces] == ["greeting", "why_me", "closing"]


def test_assemble_en():
    l = build(language="en", closing_key="z")
    assert l.pieces[0].text == "Hey" and l.language == "en"
    assert l.pieces[-2].text in CFG.closings["hh"]["en"]


# ---------- profile_numbers ----------
def test_profile_numbers_from_fact_fields_only():
    assert {"86", "5", "10", "6", "2018", "2020", "40"} <= NUMS
    assert "3000" not in NUMS and "777" not in NUMS         # зарплата и примеры вакансий — не факты


# ---------- check_letter: блокирующие ----------
def test_clean_letter_has_no_issues():
    l = letter(("greeting", "Добрый день", "code"), ("why_me", "Закрыл 86 % вакансий, 6 лет в подборе технических специалистов.", "llm"),
               ("closing", "Актуально?", "code"))
    assert issues(l) == []


def test_number_not_in_profile_blocks_and_normalizes():
    bad = letter(("why_me", "Нанял 120 человек за год.", "llm"))
    found = issues(bad)
    assert [(i.code, i.blocking, i.piece) for i in found if i.code == "number_not_in_profile"] == [("number_not_in_profile", True, "why_me")]
    ok = letter(("why_me", "Закрыл 86% вакансий и 6 лет опыта, 10 %.", "llm"))
    assert "number_not_in_profile" not in codes(issues(ok))


def test_numbers_in_code_pieces_are_not_checked():
    l = letter(("code_phrase", "Код 4521", "code"), ("contact", "+79991234567", "code"), ("why_me", "Подбираю инженеров.", "llm"))
    assert "number_not_in_profile" not in codes(issues(l))


def test_too_long_blocks_at_601_not_600():
    ok = letter(("why_me", "а" * 300 + "\n\n" + "б" * 300, "llm"))   # 600 знаков + перевод строк
    assert "too_long" not in codes(issues(ok))
    bad = letter(("why_me", "а" * 601, "llm"))
    assert [i for i in issues(bad) if i.code == "too_long" and i.blocking and i.piece is None]


def test_banned_phrases_normalized_and_word_boundary():
    l = letter(("why_me", "Моё  РЕЗЮМЕ во вложении, как и просили.", "llm"))
    assert "banned_phrase" in codes(issues(l, vacancy=RU_VACANCY))
    assert "banned_phrase" in codes(issues(letter(("why_me", "Люблю подбор.", "llm")), extra_ban=["люблю"]))
    # по границе слова: «люблю» внутри другого слова не ловится
    assert "banned_phrase" not in codes(issues(letter(("why_me", "Неулюблюсь не умею.", "llm")), extra_ban=["люблю"]))
    assert "banned_phrase" in codes(issues(letter(("why_me", "CV attached.", "llm"))))


def test_gap_admission_ru_and_en():
    for text, vac, lang in [("Опыта в крипте у меня нет.", RU_VACANCY, "ru"), ("К сожалению, нет опыта с ATS.", RU_VACANCY, "ru"),
                            ("I have no experience in fintech recruiting.", EN_VACANCY, "en"),
                            ("I don't have experience with crypto hiring.", EN_VACANCY, "en")]:
        found = issues(letter(("why_me", text, "llm"), language=lang), vacancy=vac, gender="neutral")
        assert [i for i in found if i.code == "gap_admission" and i.blocking], text
    ok = issues(letter(("why_me", "Нет проблем с удалёнкой, опыт подбора в финтехе есть.", "llm")))
    assert "gap_admission" not in codes(ok)


def test_gender_only_when_neutral_or_none_and_ru():
    text = "Вёл подбор технических специалистов."
    l = letter(("why_me", text, "llm"))
    assert "gender" in codes(issues(l, gender=None))
    assert "gender" in codes(issues(l, gender="neutral"))
    assert "gender" not in codes(issues(l, gender="male"))
    en = letter(("why_me", "I handled hiring of engineers.", "llm"), language="en")
    assert "gender" not in codes(issues(en, vacancy=EN_VACANCY, gender=None))
    assert "gender" in codes(issues(letter(("why_me", "Я рада помочь с подбором.", "llm")), gender=None))
    assert "gender" not in codes(issues(letter(("why_me", "Подбор инженеров, найм по всей команде.", "llm")), gender=None))


def test_gendered_forms_ignores_nouns():
    assert gendered_forms("Персонал и капитал.") == []
    assert gendered_forms("Я работала в финтехе.") == ["работала"]


def test_wrong_language_blocks():
    en_text = "I recruit engineers for fintech companies and run the full hiring cycle end to end."
    assert "wrong_language" in codes(issues(letter(("why_me", en_text, "llm")), vacancy=RU_VACANCY))
    ru_text = "Подбираю инженеров для финтех-компаний и веду полный цикл найма от начала до конца."
    assert "wrong_language" in codes(issues(letter(("why_me", ru_text, "llm"), language="en"), vacancy=EN_VACANCY))
    assert "wrong_language" not in codes(issues(letter(("why_me", ru_text, "llm")), vacancy=RU_VACANCY))
    assert "wrong_language" not in codes(issues(letter(("why_me", "Ок", "llm")), vacancy=RU_VACANCY))  # мало букв — не вердикт


def test_neuro_flags_block_and_dash_warns():
    contrast = issues(letter(("why_me", "Я не просто рекрутер, а партнёр бизнеса.", "llm")))
    assert any(i.code == "flag_contrast" and i.blocking for i in contrast)
    motive = issues(letter(("why_me", "Я идеально подхожу на эту роль.", "llm")))
    assert any(i.code == "flag_motivation" and i.blocking for i in motive)
    dash = issues(letter(("why_me", "Подбор техспециалистов — моя сильная сторона.", "llm")))
    assert [(i.code, i.blocking) for i in dash if i.code == "dash"] == [("dash", False)]


def test_code_pieces_are_not_flagged():
    l = letter(("closing", "Могу рассказать — если интересно. Спасибо за внимание.", "code"), ("why_me", "Подбираю инженеров.", "llm"))
    assert codes(issues(l)) == set()


def test_code_phrase_allowed_in_llm_text_for_flags():
    l = letter(("code_phrase", "я не просто рекрутер, а партнёр", "code"), ("why_me", "Подбираю инженеров.", "llm"))
    assert issues(l) == []


# ---------- check_letter: не блокирующие ----------
def test_warnings_bureaucratese_numwords_repeat():
    l = letter(("why_me", "В рамках работы нашёл три десятка инженеров для финтех-команд.", "llm"))
    found = issues(l)
    by = {i.code: i for i in found}
    assert not by["bureaucratese"].blocking and not by["number_word"].blocking
    prior = ["Привет. В рамках работы нашёл три десятка инженеров для финтех-команд, подробности ниже."]
    again = issues(l, prior_same_company=prior)
    assert "repeat_same_company" in codes(again) and not {i.code: i for i in again}["repeat_same_company"].blocking
    assert "repeat_same_company" not in codes(issues(l, prior_same_company=["Совсем другое письмо про другое."]))


def test_blocking_issues_come_first():
    l = letter(("why_me", "Нанял 999 человек — отлично.", "llm"))
    found = issues(l)
    assert [i.blocking for i in found] == sorted((i.blocking for i in found), reverse=True)


def test_bad_gap_regex_in_config_is_skipped():
    cfg = LettersCfg(gap_patterns=["(unclosed", r"\bнет\s+опыта\b"])
    found = issues(letter(("why_me", "Нет опыта в крипте.", "llm")), cfg=cfg)
    assert "gap_admission" in codes(found)


# ---------- config ----------
def test_config_defaults_and_yaml_match():
    cfg = load_cfg().letters
    assert cfg.engine == "legacy" and cfg.max_chars == 600 and cfg.retries == 1
    assert cfg.greeting.en == "Hey" and cfg.greeting.hours == {"morning": 5, "day": 12, "evening": 18}
    assert cfg.closings["tg"]["ru"][0] == "Актуально?"
    assert (cfg.facts_max, cfg.key_terms_max, cfg.manner_samples, cfg.addressee_hiring) == (2, 3, 3, True)
    assert cfg.banned_phrases == LettersCfg().banned_phrases and cfg.gap_patterns == LettersCfg().gap_patterns
    assert Config().letters.engine == "legacy"


def test_config_rejects_bad_engine_and_empty_closings():
    with pytest.raises(ValidationError):
        LettersCfg(engine="v3")
    with pytest.raises(ValidationError):
        LettersCfg(closings={"tg": {"ru": []}})


def test_addressee_and_manner_keys_load_and_regexes_compile():
    import re
    cfg = load_cfg().letters
    assert (cfg.manner_min_chars, cfg.manner_min_words, cfg.manner_perfect_min_chars,
            cfg.manner_perfect_min_words, cfg.manner_ai_min_flags) == (60, 10, 400, 60, 2)
    assert cfg.addressee_markers == LettersCfg().addressee_markers
    for lang, items in cfg.addressee_markers.items():
        assert items and all(re.compile(p, re.I) for p in items), lang
    assert re.search(cfg.addressee_markers["ru"][0], "Я основатель стартапа", re.I)
    assert re.search(cfg.addressee_markers["en"][0], "I'm the CEO of X", re.I)
    assert not re.search(cfg.addressee_markers["ru"][0], "Мы ищем рекрутера", re.I)
    with pytest.raises(ValidationError):
        LettersCfg(addressee_markers={"ru": ["(bad"]})


def test_vacancy_language_undetected_does_not_block():
    ru_text = "Подбираю инженеров для финтех-компаний и веду полный цикл найма от начала до конца."
    for vacancy in ("123", "https://example.com/job", ""):
        assert "wrong_language" not in codes(issues(letter(("why_me", ru_text, "llm")), vacancy=vacancy))
    en_text = "I recruit engineers for fintech companies and run the full hiring cycle end to end."
    assert "wrong_language" in codes(issues(letter(("why_me", en_text, "llm")), vacancy="123"))  # язык письма ru


def test_gender_nouns_not_flagged():
    assert gendered_forms("Стимул для роста команды и стол заказов.") == []


def test_gendered_closing_only_for_male_and_no_longer_banned():
    phrase = "Буду рад, если мой профиль подойдёт."
    assert phrase in CFG.closings["tg"]["ru"] and phrase in CFG.closings["hh"]["ru"]
    assert all("профиль подойд" not in b for b in CFG.banned_phrases)
    for platform in ("tg", "hh"):
        keys = [f"k{i}" for i in range(80)]
        assert phrase in {pick_closing(platform, "ru", k, CFG, "male") for k in keys}
        for gender in ("female", "neutral", None):
            assert phrase not in {pick_closing(platform, "ru", k, CFG, gender) for k in keys}
            assert all(pick_closing(platform, "ru", k, CFG, gender) for k in keys)   # набор не опустел
    # письмо с этим завершением (код-кусок) проверка не ловит; в куске нейросети — тоже не запрещено
    assert "banned_phrase" not in codes(issues(letter(("why_me", "Буду рад, если мой профиль подойдёт.", "llm"))))
    en = {pick_closing("tg", "en", f"k{i}", CFG, None) for i in range(40)}
    assert en == set(CFG.closings["tg"]["en"])      # EN род не фильтруется


def test_assemble_passes_gender_to_closing():
    for i in range(30):
        l = build(closing_key=f"k{i}", gender=None)
        assert "рад" not in next(p.text for p in l.pieces if p.kind == "closing").lower().split()[:2]

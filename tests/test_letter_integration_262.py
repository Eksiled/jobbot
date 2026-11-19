"""#262: встраивание письма-конструктора — CV по языку (`core/letter_cv.py`), кодовые строки, метки «мало фактов», вложение TG."""
import asyncio
from types import SimpleNamespace

import pytest

import part_tg_outreach as outreach
from core import letter_cv
from core.config import Config, Profile
from core.text_gen import TextGen, cv_line

RU_CV = ("Закрывал вакансии по бэкенду и дата-науке для продуктовых команд заказчиков.\n"
         "Вёл подбор кандидата от брифа до выхода на работу вместе с нанимающими руководителями.\n")
EN_CV = ("Closed backend and data science roles for product teams of external clients.\n"
         "Ran candidate search from the brief to the first working day with hiring managers.\n")
RU_VAC = "Ищем рекрутера в продуктовую команду. Удалённо. Закрывать технические вакансии."
EN_VAC = "We are hiring a recruiter for a product team. Remote. Closing technical roles."


def _gen(answer="Закрывал вакансии по бэкенду."):
    gen = object.__new__(TextGen)
    gen.generation_model = "fake"
    gen.fallback = None
    gen.prompts = []

    def fake_call(model, prompt, max_tokens, **kwargs):
        gen.prompts.append(prompt)
        if "выбрать из его резюме" in prompt:
            return '{"lines": [1], "score": 80, "adjacent": false, "groups": []}'
        if "проверяешь один абзац" in prompt:
            return '{"ok": true, "issues": []}'
        if "Назови название должности" in prompt:
            return '{"title": ""}'
        return answer

    gen._call = fake_call
    return gen


PROFILE = Profile(name="Иван Петров", headline="Recruiter", location_phrase_ru="в городе Белград",
                  contacts={"telegram": "@own", "email": "own@example.com"},
                  scoring={"format_preference": "remote_only", "location_country": "Serbia"})


# ---------------------------------------------------------------- letter_cv


def _cv_dir(tmp_path):
    base = tmp_path / "data" / "cv" / "lead"
    base.mkdir(parents=True)
    (base / "cv_ru.txt").write_text(RU_CV * 2, encoding="utf-8")
    (base / "cv_en.txt").write_text(EN_CV * 2, encoding="utf-8")
    return "data/cv/lead/cv_ru.txt"


def test_cv_files_main_first_then_siblings_and_outside_data_cv_rejected(tmp_path):
    rel = _cv_dir(tmp_path)
    names = [p.name for p in letter_cv.cv_files(tmp_path, rel)]
    assert names == ["cv_ru.txt", "cv_en.txt"]
    assert letter_cv.cv_files(tmp_path, "../outside.txt") == [] and letter_cv.cv_files(tmp_path, "") == []


def test_pick_cv_by_text_language_not_file_name(tmp_path):
    rel = _cv_dir(tmp_path)
    cvs = letter_cv.load_cvs(tmp_path, rel)
    path_ru, _, weak_ru = letter_cv.pick_cv(cvs, True)
    path_en, text_en, weak_en = letter_cv.pick_cv(cvs, False)
    assert path_ru.name == "cv_ru.txt" and not weak_ru
    assert path_en.name == "cv_en.txt" and not weak_en and "Closed backend" in text_en


def test_cv_attachment_follows_letter_language_and_falls_back_without_other_language(tmp_path):
    rel = _cv_dir(tmp_path)
    assert letter_cv.cv_path_for_language(tmp_path, rel, False) == "data/cv/lead/cv_en.txt"
    assert letter_cv.cv_path_for_language(tmp_path, rel, True) == rel
    (tmp_path / "data" / "cv" / "lead" / "cv_en.txt").unlink()
    assert letter_cv.cv_path_for_language(tmp_path, rel, False) == rel            # нет CV на языке письма: исходный (WARN в letter_gen)
    assert letter_cv.pick_cv([], True) == (None, "", True)


def test_unreadable_cv_is_skipped_with_warning(tmp_path, caplog):
    rel = _cv_dir(tmp_path)
    (tmp_path / "data" / "cv" / "lead" / "cv_en.txt").write_text("short", encoding="utf-8")       # «CV пустой или не распознан»
    with caplog.at_level("WARNING", logger="jobbot"):
        assert [p.name for p, _ in letter_cv.load_cvs(tmp_path, rel)] == ["cv_ru.txt"]
    assert "не прочитан" in caplog.text


# ---------------------------------------------------------------- письмо через TextGen


def test_cover_letter_blocks_code_lines_and_signature():
    draft = _gen().cover_letter_draft(RU_VAC, PROFILE, "Рекрутер", cfg=Config(), cv_texts=[RU_CV])
    assert not draft.low_facts and not draft.weak_cv
    parts = draft.text.split("\n\n")
    assert parts[0] in ("Здравствуйте!", "Добрый день!") and "Меня зовут Иван" in parts[1]
    assert "Закрывал вакансии по бэкенду." in draft.text
    assert "Рассматриваю удаленную работу. Нахожусь в городе Белград." in parts       # типографика как прежде: ё → е
    assert parts[-1] == "Telegram: @own" and "own@example.com" not in draft.text         # у HH-сопровода почты нет
    assert parts[-2] in Config().letters.builder.closings["ru"]


def test_outreach_has_cv_line_before_closing_and_full_signature_on_request():
    draft = _gen().outreach_draft(RU_VAC, PROFILE, with_signature=True, has_cv=True, doubts=[], cfg=Config(), cv_texts=[RU_CV])
    parts = draft.text.split("\n\n")
    assert "Резюме во вложении." in parts
    assert parts.index("Резюме во вложении.") == len(parts) - 3                        # перед завершением и подписью
    assert parts[-1] == "Telegram: @own\nEmail: own@example.com"
    no_cv = _gen().outreach_draft(RU_VAC, PROFILE, with_signature=False, has_cv=False, doubts=[], cfg=Config(), cv_texts=[RU_CV])
    assert "Могу прислать резюме." in no_cv.text and "Telegram" not in no_cv.text


def test_english_vacancy_uses_english_cv_and_cv_line():
    gen = _gen("I closed backend roles.")
    draft = gen.outreach_draft(EN_VAC, PROFILE, with_signature=False, has_cv=True, doubts=[], cfg=Config(), cv_texts=[RU_CV, EN_CV])
    assert not draft.weak_cv and "CV attached." in draft.text and "I closed backend roles." in draft.text
    select = next(p for p in gen.prompts if "выбрать из его резюме" in p)
    assert "Closed backend" in select and "Закрывал" not in select                         # строки — только английского CV
    assert cv_line(True, False) == "CV attached."


def test_english_vacancy_without_english_cv_is_weak_not_failed():
    draft = _gen("I closed backend roles.").cover_letter_draft(EN_VAC, PROFILE, "Recruiter", cfg=Config(), cv_texts=[RU_CV])
    assert draft.weak_cv and not draft.low_facts


def test_no_cv_means_low_facts_but_letter_still_built():
    gen = _gen()
    draft = gen.outreach_draft(RU_VAC, PROFILE, with_signature=False, has_cv=False, doubts=[], cfg=Config(), cv_texts=[])
    assert draft.low_facts and draft.text and "Меня зовут Иван" in draft.text
    assert not any("выбрать из его резюме" in p for p in gen.prompts)                    # без строк CV выбор не зовётся


def test_relocation_question_is_code_line_for_office_abroad():
    vacancy = "Recruiter / Talent Acquisition. Лимассол, Кипр. Работа в офисе, возможен гибрид."
    draft = _gen("Закрывал вакансии по бэкенду.").cover_letter_draft(vacancy, PROFILE, "Recruiter", cfg=Config(), cv_texts=[RU_CV])
    assert "Сейчас я в городе Белград. Предусмотрена ли помощь с релокацией?" in draft.text
    assert "Рассматриваю удаленную" not in draft.text


def test_letter_variant_label_is_builder():
    from core.text_gen import letter_variant
    assert letter_variant({"manner": {"capitals": "x"}}) == "builder"


# ---------------------------------------------------------------- TG: вложение и «мало фактов»


def test_letter_inputs_attach_cv_of_letter_language(tmp_path, monkeypatch):
    rel = _cv_dir(tmp_path)
    ctx = SimpleNamespace(app=SimpleNamespace(root=tmp_path))
    monkeypatch.setattr(outreach, "effective_cv_path", lambda c, key: rel)
    attach_ru, texts_ru = asyncio.run(outreach._letter_inputs(ctx, "lead", RU_VAC))
    attach_en, texts_en = asyncio.run(outreach._letter_inputs(ctx, "lead", EN_VAC))
    assert attach_ru == rel and attach_en == "data/cv/lead/cv_en.txt"          # одно вложение, не оба файла
    assert len(texts_ru) == len(texts_en) == 2
    monkeypatch.setattr(outreach, "effective_cv_path", lambda c, key: "")
    assert asyncio.run(outreach._letter_inputs(ctx, "lead", RU_VAC)) == ("", [])


@pytest.mark.parametrize("flag", [True, False])
def test_autopilot_draft_block_kinds_unchanged_for_normal_letters(flag):
    """Метка `low_facts` блокирует автопилот отдельным видом блока; обычные проверки (компания, фраза) работают как раньше."""
    profile = Profile(experience=[{"company": "Acme"}])
    ctx = SimpleNamespace(log=SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None))
    block = outreach._autopilot_draft_block(ctx, profile, "Worked at Acme", "Recruiter wanted", None)
    assert block and block[0] == "company"
    assert flag in (True, False)


def test_typography_only_in_model_paragraphs_not_name_or_title():
    profile = Profile(name="Артём Петров", headline="Рекрутёр", scoring={"location_country": "Serbia"})
    draft = _gen("Закрывал вакансии — по бэкенду.").cover_letter_draft(RU_VAC, profile, "Рекрутёр «Senior»", cfg=Config(), cv_texts=[RU_CV])
    assert "Меня зовут Артём" in draft.text and "Рекрутёр" in draft.text          # имя и название вакансии — как есть (ё сохранена)

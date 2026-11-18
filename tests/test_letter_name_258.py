"""B100 (#258): имя кандидата не стоит в начале письма; в промпт письма имя не попадает."""
from core.config import Config, Profile
from core.letter_name import name_in_opening, name_tokens
from core.text_gen import TextGen, render_profile, render_profile_for_letter

NAME = "Виктор Сафонов"
BAD = "Здравствуйте, Виктор Сафонов, Recruitment Lead с шестью годами опыта.\n\nРаботал с крипто.\n\nРезюме во вложении."
GOOD = "Здравствуйте!\n\nRecruitment Lead с шестью годами опыта в executive search.\n\nРезюме во вложении."


def test_name_in_greeting_found():
    assert name_in_opening(BAD, NAME) == ["виктор", "сафонов"]


def test_clean_opening_and_name_later_not_flagged():
    assert name_in_opening(GOOD, NAME) == []
    late = GOOD + "\n\nСо мной можно связаться, меня зовут Виктор."
    assert name_in_opening(late, NAME) == []          # проверка — только начало письма


def test_word_boundary_and_case_endings():
    assert name_in_opening("Здравствуйте! Рекомендация от Викторины.", NAME) == []   # подстрока ≠ слово
    assert name_in_opening("Здравствуйте! Я, Виктора Сафонова, …", NAME) == ["виктор", "сафонов"]   # падежные окончания
    assert name_in_opening("Здравствуйте! Пишет Сафонова.", NAME) == []      # одно слово — не самопредставление


def test_addressee_with_the_candidates_first_name_is_not_a_finding():
    assert name_in_opening("Здравствуйте, Виктор!\n\nRecruitment Lead с шестью годами опыта.", NAME) == []
    assert name_in_opening("Hello Victor, I am a recruiter.", "Victor Safonov") == []
    assert name_in_opening("Здравствуйте, Виктор Сергеевич Сафонов!", "Виктор Сергеевич Сафонов") == ["виктор", "сергеевич", "сафонов"]
    assert name_in_opening("Здравствуйте, Виктор!", "Виктор") == []         # имя из одного слова не проверяется


def test_english_and_empty_name():
    assert name_in_opening("Hello, Victor Safonov here. I am a recruiter.", "Victor Safonov") == ["victor", "safonov"]
    assert name_in_opening(BAD, "") == []
    assert name_in_opening("", NAME) == []
    assert name_tokens("Ли Ян-Мария") == ["мария"]       # слова короче 3 букв не берём


def test_letter_profile_has_no_name_but_full_profile_keeps_it():
    profile = Profile(name=NAME, headline="Recruitment Lead")
    assert NAME not in render_profile_for_letter(profile) and "Имя:" not in render_profile_for_letter(profile)
    assert NAME in render_profile(profile)


def _gen(answer):
    """TextGen с заглушкой нейросети (#262): выбор строки 1, судья ok, перефраз — `answer`."""
    gen = object.__new__(TextGen)
    gen.generation_model = "m"
    gen.fallback = None
    gen.paraphrases = 0

    def fake_call(model, prompt, max_tokens, **kw):
        if "выбрать из его резюме" in prompt:
            return '{"lines": [1], "score": 80, "adjacent": false, "groups": []}'
        if "проверяешь один абзац" in prompt:
            return '{"ok": true, "issues": []}'
        if "Назови название должности" in prompt:
            return '{"title": ""}'
        gen.paraphrases += 1
        return answer

    gen._call = fake_call
    return gen


CV = "Закрывал вакансии по бэкенду и дата-науке для продуктовых команд заказчиков."


def test_full_name_in_paragraph_is_rejected_once_retried_and_dropped():
    """#258 в конструкторе: приветствие и представление — код (имя только первым словом), абзац с полным именем кандидата — отказ."""
    gen = _gen("Виктор Сафонов закрывал вакансии по бэкенду.")
    cfg = Config()
    cfg.letters.builder.verbatim_fallback = False      # #266: без дословного запасного хода абзац выбрасывается
    draft = gen.cover_letter_draft("Нужен рекрутер", Profile(name=NAME, headline="Recruiter"), cfg=cfg, cv_texts=[CV])
    assert gen.paraphrases == 2 and draft.low_facts                # один повтор, затем абзац выброшен
    assert "Сафонов" not in draft.text and "Меня зовут Виктор" in draft.text


def test_clean_paragraph_passes_and_greeting_has_no_name():
    gen = _gen("Закрывал вакансии по бэкенду.")
    draft = gen.cover_letter_draft("Нужен рекрутер", Profile(name=NAME, headline="Recruiter"), cfg=Config(), cv_texts=[CV])
    assert gen.paraphrases == 1 and not draft.low_facts
    assert draft.text.split("\n\n")[0] in ("Здравствуйте!", "Добрый день!")

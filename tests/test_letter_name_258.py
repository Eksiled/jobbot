"""B100 (#258): имя кандидата не стоит в начале письма; в промпт письма имя не попадает."""
from types import SimpleNamespace

from core.config import LettersCfg, Profile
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
    assert name_in_opening("Здравствуйте! Пишет Сафонова.", NAME) == ["сафонов"]


def test_english_and_empty_name():
    assert name_in_opening("Hello, Victor Safonov here. I am a recruiter.", "Victor Safonov") == ["victor", "safonov"]
    assert name_in_opening(BAD, "") == []
    assert name_in_opening("", NAME) == []
    assert name_tokens("Ли Ян-Мария") == ["мария"]       # слова короче 3 букв не берём


def test_letter_profile_has_no_name_but_full_profile_keeps_it():
    profile = Profile(name=NAME, headline="Recruitment Lead")
    assert NAME not in render_profile_for_letter(profile) and "Имя:" not in render_profile_for_letter(profile)
    assert NAME in render_profile(profile)


class _Fake(TextGen):
    def __init__(self, letters):
        self.relevance_model = self.generation_model = "m"
        self.fallback = None
        self.gen, self.letters = [], list(letters)

    def _call(self, model, prompt, max_tokens, temperature=0.6, **kw):
        self.gen.append(prompt)
        return self.letters.pop(0)


def _run(fake):
    cfg = SimpleNamespace(letters=LettersCfg(fact_check=False))
    return fake._letter_draft("PROMPT", 500, "Нужен рекрутёр", [], SimpleNamespace(name=NAME), russian=True, cfg=cfg)


def test_name_in_greeting_triggers_one_regen():
    fake = _Fake([BAD, GOOD])
    assert _run(fake) == GOOD
    assert len(fake.gen) == 2 and "candidate's own name" in fake.gen[1]


def test_clean_letter_not_regenerated():
    fake = _Fake([GOOD])
    assert _run(fake) == GOOD and len(fake.gen) == 1


def test_still_bad_after_retry_keeps_letter_without_loop():
    fake = _Fake([BAD, BAD])
    assert _run(fake) == BAD and len(fake.gen) == 2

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
    fake = _Fake([BAD, BAD, BAD, BAD, BAD])
    assert _run(fake) == BAD and len(fake.gen) == 2          # каждая причина — не больше одного повтора


def _run_profile(fake, profile, *, fact_check=False):
    cfg = SimpleNamespace(letters=LettersCfg(fact_check=fact_check))
    return fake._letter_draft("PROMPT", 500, "Нужен рекрутёр", [], profile, russian=True, cfg=cfg)


def test_name_retry_that_brings_a_company_back_is_retried_again():
    profile = Profile(name=NAME, experience=[{"company": "Acme"}])
    leaky = "Здравствуйте!\n\nRecruitment Lead, работал в Acme.\n\nРезюме во вложении."
    fake = _Fake([BAD, leaky, GOOD])
    assert _run_profile(fake, profile) == GOOD and len(fake.gen) == 3
    assert "candidate's own name" in fake.gen[2] and "forbidden names" in fake.gen[2]       # требования копятся


class _FactFake(_Fake):
    def _call(self, model, prompt, max_tokens, temperature=0.6, **kw):
        if "Ты проверяешь готовое письмо" in prompt:
            return self.checks.pop(0)
        return super()._call(model, prompt, max_tokens, temperature, **kw)


def test_fact_check_regeneration_with_the_name_is_rejected():
    fake = _FactFake([GOOD, BAD])
    fake.checks = ['{"claims": [{"quote": "шестью годами", "problem": "нет в профиле"}]}']
    assert _run_profile(fake, Profile(name=NAME), fact_check=True) == GOOD      # кандидат с именем не принят, прежний вариант остался

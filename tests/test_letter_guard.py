"""Тесты LetterGuard: защита письма от чужих чисел/ссылок/контактов."""
import types

from core.letter_guard import LetterGuard, from_profile
from core.text_gen import render_profile


def test_clean_letter_no_violations():
    g = LetterGuard(allowed_numbers={"6", "88"})
    assert g.check("Опыт 6 лет, 88% прошли испытательный срок.") == []


def test_foreign_number_flagged():
    g = LetterGuard(allowed_numbers={"6"})
    v = g.check("Звоните на 12345 для связи.")
    assert any("12345" in x for x in v)


def test_salary_extra_numbers_allowed():
    g = LetterGuard(allowed_numbers=set())
    assert g.check("Зарплата 300000 мне подходит.", extra_numbers={"300000"}) == []


def test_email_phone_tg_flagged():
    g = LetterGuard()
    v = g.check("Пишите bad@evil.com или +7 900 123 45 67 или @recruiter_bot сюда")
    joined = " ".join(v)
    assert "email" in joined
    assert "телефон" in joined
    assert "@" in joined


def test_url_whitelist():
    g = LetterGuard(allowed_url_prefixes={"https://github.com/me"})
    assert g.check("Мой код: https://github.com/me/proj") == []
    v = g.check("Смотрите https://evil.ru/phish")
    assert any("ссылка" in x for x in v)


def test_max_length():
    g = LetterGuard(max_length=10)
    assert any("объём" in x for x in g.check("x" * 20))


def _profile():
    return types.SimpleNamespace(
        name="Иван", headline="", summary="6 лет опыта, 88% прошли",
        target_roles=[], location="", domains=[], skills=[], metrics=["13 из 20"],
        experience=[], education=[], languages=[],
        contacts={"github": "https://github.com/me"}, style={})


def test_from_profile_allows_profile_numbers_and_links():
    g = from_profile(_profile())
    # числа из профиля (6, 88, 13, 20) — разрешены
    assert g.check("Опыт 6 лет, 88%, перевёл 13 из 20.") == []
    # github из контактов — в белом списке
    assert g.check("Код: https://github.com/me/x") == []
    # чужое число — ловится
    assert any("99999" in x for x in g.check("Код 99999"))


def test_profile_contacts_are_rendered_and_allowed():
    profile = _profile()
    profile.contacts.update(telegram="@Cand_Example", email="ivan.primerov@example.com")
    rendered = render_profile(profile)
    assert "@Cand_Example" not in rendered
    assert "ivan.primerov@example.com" not in rendered
    guard = from_profile(profile)
    assert guard.check("Telegram: @Cand_Example, email: ivan.primerov@example.com") == []
    assert guard.check("Telegram: @CAND_EXAMPLE, email: IVAN.PRIMEROV@EXAMPLE.COM") == []
    violations = guard.check("Telegram: @ivan_primerov, email: hr@randomcorp.com")
    assert any("@ivan_primerov" in v for v in violations)
    assert any("hr@randomcorp.com" in v for v in violations)


def test_telegram_url_allows_exact_url_and_handle_only():
    profile = _profile()
    profile.contacts["telegram"] = "https://t.me/Cand_Example"
    guard = from_profile(profile)
    assert guard.check("Telegram: https://t.me/Cand_Example") == []
    assert guard.check("Telegram: @Cand_Example") == []
    assert guard.check("Telegram: https://t.me/Cand_Example_other")

"""Regression tests for HH nanny card-level status classification."""

from part_hh.nanny import _classify, _is_application, _merge_page, _origin_tag, _unknown_badges


def _out(text):
    result = _classify(text)
    return result[0] if result else None


def test_only_explicit_status_badge_is_classified():
    assert _out("Собеседование") == "interview"
    assert _out("Приглашение на собеседование") == "interview"
    assert _out("Выход на работу") == "offer"
    assert _out("Отказ") == "reject"
    for badge in ("Просмотрен", "Просмотрено", "Просмотрен работодателем", "Просмотрено работодателем"):
        assert _out(badge) == "viewed"


def test_pages_deduplicate_first_and_unknown_summary_includes_all():
    collected = {}
    items = [{"id": str(i), "text": "Удалить", "status": None, "badges": ["новый статус"]} for i in range(12)]
    assert _merge_page(collected, items) == 12
    assert _merge_page(collected, [{**items[0], "status": "Отказ"}]) == 0
    assert collected['0']['status'] is None
    summary = _unknown_badges(list(collected.values()))
    assert "0: ['новый статус']" in summary
    assert "10:" in summary


def test_unviewed_status_is_pending_even_with_unicode_spaces():
    assert _out("Не просмотрен") == "pending"
    assert _out("Не\u00a0просмотрен") == "pending"
    assert _out("Не\u202fпросмотрено") == "pending"


def test_navigation_and_card_copy_cannot_become_outcomes():
    assert _out("Собеседование 2") is None
    assert _out("Ожидание 36") is None
    assert _out("Не просмотрен · Отказаться от отклика") is None
    assert _out("Recruiter · Приглашение на собеседование") is None
    assert _out("Recruiter · Просмотрен работодателем") is None


def test_is_application_vs_recommendation():
    app = "Отказ Senior Recruiter Оставить отзыв Перейти в чат Усилить отклик Удалить"
    rec = "Эксперт по подбору персонала Опыт 3-6 лет Можно удалённо Откликнитесь среди первых"
    assert _is_application(app) is True
    assert _is_application(rec) is False


def test_delete_marks_closed_application():
    assert _is_application("Отказ Senior Recruiter Удалить") is True
    assert _is_application("Можно удалённо Откликнуться") is False


def test_origin_tag_marks_bot():
    assert _origin_tag("bot") == " — 🤖 отклик бота"
    assert _origin_tag("manual") == " — ручной"
    assert _origin_tag(None) == " — ручной"

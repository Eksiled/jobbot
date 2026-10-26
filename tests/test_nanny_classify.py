"""Регрессия на классификатор HH-няни.

23.10.26 няня массово налепила ложных «Отказов»: голая подстрока «отказ» ловила
кнопку «Отказаться от отклика» (отзыв СВОЕГО отклика, есть почти на каждом активном).
Тут фиксируем, что отзыв != отказ работодателя, а реальные статусы распознаются.
"""
from part_hh.nanny import _classify, _is_application, _origin_tag


def _out(text):
    r = _classify(text)
    return r[0] if r else None


def test_withdraw_button_is_not_reject():
    # «Отказаться от отклика» — активный отклик, НЕ отказ работодателя
    assert _out("Recruiter (HFT) · Компания · Отказаться от отклика") is None
    assert _out("HR Business Partner · Ожидает ответа · Отказаться") is None


def test_real_reject_detected():
    assert _out("Senior Recruiter · Отказ · 15 октября") == "reject"
    assert _out("Talent Sourcer · Вам отказали") == "reject"
    assert _out("HRD · Работодатель отказал") == "reject"
    assert _out("· Вам отказано ·") == "reject"


def test_invite_and_reply():
    assert _out("Recruiter · Приглашение на собеседование") == "interview"
    assert _out("· Назначено интервью ·") == "interview"
    assert _out("IT-рекрутер · Просмотрено работодателем") == "reply"


def test_not_viewed_is_not_reply():
    # «Не просмотрено» содержит «просмотрено», но это НЕ рассмотренный отклик
    assert _out("Talent Sourcer · Не просмотрено") is None
    assert _out("HR Business Partner · Не просмотрено · Отказаться") is None


def test_nothing_on_plain_title():
    assert _out("Recruiter / Talent Acquisition Partner") is None
    assert _out("") is None


def test_full_card_reject_badge():
    # Полная карточка нового UI HH: бейдж «Отказ» + чипы/кнопки. B30: раньше бейдж
    # обрезался при извлечении; теперь берём карточку целиком -> reject. «откликов»/
    # «отзыв» в тексте не должны ломать классификацию.
    card = ("Отказ Ведущий эксперт по оценке персонала Revoluterra сегодня "
            "Был онлайн сегодня Разбирает 90% откликов Оставить отзыв Перейти в чат "
            "Усилить отклик Удалить")
    assert _out(card) == "reject"


def test_full_card_no_badge_is_none():
    # Карточка без статус-бейджа (чипы/кнопки есть) — статус НЕ выдумываем.
    card = ("Recruiter Company сегодня Был онлайн сегодня Разбирает 90% откликов "
            "Оставить отзыв Перейти в чат Усилить отклик Удалить")
    assert _out(card) is None


def test_is_application_vs_recommendation():
    # B30-побочка: на странице откликов есть и рекомендованные вакансии. Отклик = кнопки
    # чат/усилить/отзыв; рекомендация = «Откликнуться»/«Опыт N лет» и т.п. — её не считаем.
    app = ("Отказ Ведущий эксперт Revoluterra Был онлайн сегодня "
           "Оставить отзыв Перейти в чат Усилить отклик Удалить")
    rec = ("Эксперт по подбору персонала Опыт 3-6 лет Можно удалённо Мираторг "
           "4.1 • 2483 отзыва Москва Откликнитесь среди первых")
    assert _is_application(app) is True
    assert _is_application(rec) is False


def test_is_application_closed_vacancy_has_delete():
    # Отклик на закрытую вакансию может не иметь чата/усиления, но «Удалить» есть всегда.
    # И «Можно удалённо» НЕ должно ложно матчить «удалить».
    assert _is_application("Отказ Senior Recruiter Был онлайн вчера Удалить") is True
    assert _is_application("Recruiter Опыт 3-6 лет Можно удалённо Откликнуться") is False


def test_origin_tag_marks_bot():
    # Отказ/статус по отклику БОТА должен быть явно помечен (пользователь просил 26.10).
    assert _origin_tag("bot") == " — 🤖 отклик бота"
    assert _origin_tag("manual") == " — ручной"
    assert _origin_tag(None) == " — ручной"

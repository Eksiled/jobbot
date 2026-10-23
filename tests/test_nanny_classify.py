"""Регрессия на классификатор HH-няни.

23.10.26 няня массово налепила ложных «Отказов»: голая подстрока «отказ» ловила
кнопку «Отказаться от отклика» (отзыв СВОЕГО отклика, есть почти на каждом активном).
Тут фиксируем, что отзыв != отказ работодателя, а реальные статусы распознаются.
"""
from part_hh.nanny import _classify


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

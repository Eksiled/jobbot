"""Тесты парсеров ответов LLM и нормализации хэша (чистая логика, без сети)."""
from core.db import content_hash
from core.text_gen import TextGen


def test_parse_score_basic():
    assert TextGen._parse_score("73\nхорошо подходит")[0] == 73
    assert TextGen._parse_score("0\nнет")[0] == 0
    assert TextGen._parse_score("200")[0] is None
    assert TextGen._parse_score("")[0] is None


def test_parse_score_reason():
    score, reason = TextGen._parse_score("80\nLead в финтехе")
    assert score == 80 and "финтех" in reason


def test_parse_relevance_verdict():
    assert TextGen._parse_relevance("RELEVANT\nпричина")[0] is True
    assert TextGen._parse_relevance("REJECT\nне то")[0] is False
    # преамбула: берём вердикт, который встретился раньше
    assert TextGen._parse_relevance("Ответ: RELEVANT, не REJECT")[0] is True
    assert TextGen._parse_relevance("сначала REJECT потом RELEVANT")[0] is False
    assert TextGen._parse_relevance("непонятный ответ")[0] is None
    assert TextGen._parse_relevance("No verdict\nthe role is relevant")[0] is None
    assert TextGen._parse_relevance("No verdict\nREJECT")[0] is False
    assert TextGen._parse_relevance("relevant\nreason")[0] is True


def test_parse_analysis_json():
    raw = ('{"score": 73, "reason": "ok", "summary": "s", "format": "удалёнка", '
           '"domain": "финтех", "company": "Co", "salary": "от 3000", "salary_fit": "в рамках"}')
    d = TextGen._parse_analysis(raw)
    assert d["score"] == 73
    assert d["format"] == "удалёнка"
    assert d["salary_fit"] == "в рамках"
    assert d["domain"] == "финтех"


def test_parse_analysis_fenced_and_garbage():
    d = TextGen._parse_analysis("```json\n{\"score\": 20}\n```")
    assert d["score"] == 20
    assert d["format"] == "не указан"      # дефолт для отсутствующего поля
    d2 = TextGen._parse_analysis("совсем мусор score 55 бла")
    assert d2["score"] == 55               # фолбэк-регекс вытащил число
    d3 = TextGen._parse_analysis("ничего")
    assert d3["score"] is None


def test_content_hash_normalization():
    a = "РЕКРУТЕР в ENGLUNO! https://t.me/x?ref=1"
    b = "📢 рекрутер в engluno https://t.me/x?ref=99"   # эмодзи/ссылка/регистр отличаются
    assert content_hash(a) == content_hash(b)
    assert content_hash("другая вакансия") != content_hash(a)
    assert content_hash("") == ""
    assert content_hash("ёжик") == content_hash("ежик")   # ё -> е

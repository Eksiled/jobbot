"""Правило «повтор вакансии» — чистая функция без I/O (B97, #180; переиспользуется в #181).

Одна и та же вакансия публикуется отдельными объявлениями (LinkedIn — по стране). Повтор = совпадают компания,
позиция, начало текста описания, и публикации разделяет меньше окна. Сравнение структурное, по словам
(класс A), а не подстрокой. Нет данных для сравнения → `None`, не «повтор» и не «не повтор» (класс B).
"""
import re
from datetime import UTC, datetime

_WORD = re.compile(r'\w+')


def words(value) -> list[str]:
    """Слова строки: casefold, ё→е, без пунктуации."""
    return _WORD.findall(str(value or '').casefold().replace('ё', 'е'))


def text_head(text, limit: int) -> str:
    """Подпись описания: первые `limit` слов через пробел ('' — текста нет)."""
    return ' '.join(words(text)[:max(limit, 0)])


def _parse_date(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _company(rec):
    return ' '.join(words(rec.get('company_slug') or rec.get('company')))


def _text_overlap(a: list[str], b: list[str]) -> float:
    """Доля общих слов от меньшей подписи (множества слов: устойчиво к вставке «Location: …»)."""
    sa, sb = set(a), set(b)
    return len(sa & sb) / min(len(sa), len(sb))


def is_repeat(a: dict, b: dict, *, window_days: float = 7, min_words: int = 8,
              min_overlap: float = 0.8) -> bool | None:
    """Это одна вакансия, опубликованная дважды?

    `a`, `b` — словари с ключами: company_slug / company, title, text_head (из `text_head`), date
    (`posted_at`, если нет — `created_at`). Результат: True — повтор; False — разные вакансии;
    None — не хватает данных (пустая подпись текста короче `min_words` слов или нечитаемая/пустая дата).
    Компания и позиция сравниваются первыми: расхождение — это уверенное False и без текста/даты.
    """
    company_a, company_b = _company(a), _company(b)
    title_a, title_b = words(a.get('title')), words(b.get('title'))
    if not (company_a and company_b and title_a and title_b):
        return None
    if company_a != company_b or title_a != title_b:
        return False
    head_a, head_b = words(a.get('text_head')), words(b.get('text_head'))
    if len(head_a) < min_words or len(head_b) < min_words:
        return None
    date_a, date_b = _parse_date(a.get('date')), _parse_date(b.get('date'))
    if date_a is None or date_b is None:
        return None
    if _text_overlap(head_a, head_b) < min_overlap:
        return False
    return abs(date_a - date_b).total_seconds() < window_days * 86400

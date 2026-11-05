"""Направление вакансий канала независимо от жанра и бизнес-домена."""
from __future__ import annotations

from part_tg_monitor.filtering import _kw_hit

DIRECTIONS = (
    "hr", "engineering", "data", "product", "design", "marketing", "sales",
    "finance", "support_ops", "other",
)

# Только профессии и специализации, а не слова вроде crypto или fintech: сфера
# компании сама по себе не говорит, кого именно она нанимает.
MARKERS: dict[str, tuple[str, ...]] = {
    "hr": ("рекрут", "подбор персонала", "кадров", "hr", "recruit", "talent acquisition", "human resources"),
    "engineering": ("разработчик", "программист", "тестировщик", "инженер по тестированию", "developer", "software engineer", "backend", "frontend", "devops", "qa engineer"),
    "data": ("data scientist", "data analyst", "data engineer", "machine learning", "ml engineer", "аналитик данных", "анализ данных", "машинное обучение"),
    "product": ("product manager", "product owner", "project manager", "delivery manager", "продакт менеджер", "продуктовый менеджер", "менеджер проекта", "проектный менеджер"),
    "design": ("designer", "ux", "ui", "дизайнер", "дизайн"),
    "marketing": ("marketing", "marketer", "smm", "content manager", "media buyer", "growth manager", "маркетолог", "маркетинг", "контент менеджер", "медиабайер"),
    "sales": ("sales", "business development", "account manager", "продаж", "менеджер по продажам", "аккаунт менеджер"),
    "finance": ("finance", "financial analyst", "accountant", "accounting", "trader", "trading", "финанс", "бухгалтер", "трейдер", "торговля криптовалют"),
    "support_ops": ("customer support", "support specialist", "operations manager", "office manager", "администратор", "поддержка клиентов", "операционный менеджер", "офис менеджер"),
}


def direction_scores(posts: list[str]) -> dict[str, int]:
    """Считаем посты с маркером, а не повторения слова внутри одного поста."""
    return {
        direction: sum(any(_kw_hit(post, marker) for marker in markers) for post in posts)
        for direction, markers in MARKERS.items()
    }


def classify_direction(
    posts: list[str], *, min_hits: int = 2, min_margin: float = 0.34,
) -> tuple[str, float]:
    """Выбрать направление при достаточном числе постов и отрыве от второго.

    Порог отрыва намеренный: криптоканал с HR и dev вакансиями не должен
    принудительно попадать в одну категорию. Уверенность — произведение доли
    лидера среди всех попаданий и относительного отрыва от второго места.
    """
    scores = direction_scores(posts)
    ranked = sorted(scores, key=scores.get, reverse=True)
    top, second = scores[ranked[0]], scores[ranked[1]]
    if not top:
        return "other", 0.0
    margin = (top - second) / top
    confidence = (top / sum(scores.values())) * margin
    if top < min_hits or margin < min_margin:
        return "other", 0.0
    return ranked[0], confidence

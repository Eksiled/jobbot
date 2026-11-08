"""Направление вакансий канала независимо от жанра и бизнес-домена."""
from __future__ import annotations

from core.text_match import _kw_hit

DIRECTIONS = (
    "hr", "engineering", "data", "product", "design", "marketing", "sales",
    "finance", "support_ops", "mixed", "other",
)

DIRECTION_LABELS = {
    'hr': 'HR / рекрутинг', 'product': 'Продукт / проекты', 'engineering': 'Разработка',
    'data': 'Данные', 'design': 'Дизайн', 'marketing': 'Маркетинг', 'sales': 'Продажи',
    'finance': 'Финансы', 'support_ops': 'Поддержка / операции', 'mixed': 'Смешанные',
}


def direction_label(direction: str) -> str:
    """Return the display label, falling back to the direction code."""
    return DIRECTION_LABELS.get(direction, direction)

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


def profile_direction(profile) -> str | None:
    explicit = getattr(profile, 'direction', '')
    if explicit in MARKERS:
        return explicit
    text = ' '.join([getattr(profile, 'headline', '') or '',
                     *(getattr(profile, 'target_roles', None) or [])])
    scores = {direction: sum(bool(_kw_hit(text, marker)) for marker in markers)
              for direction, markers in MARKERS.items()}
    best = max(scores.values(), default=0)
    winners = [direction for direction, score in scores.items() if score == best]
    return winners[0] if best and len(winners) == 1 else None


def active_directions(app) -> list[str]:
    directions = []
    for profile in app.profiles.values() if app.profiles else [app.profile]:
        direction = profile_direction(profile)
        if direction and direction not in directions:
            directions.append(direction)
    if not directions and app.cfg.hashtag.target_direction is not None:
        directions.append(app.cfg.hashtag.target_direction)
    return directions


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
    if top >= min_hits and margin >= min_margin:
        return ranked[0], confidence
    if sum(value > 0 for value in scores.values()) >= 2 and sum(scores.values()) >= min_hits:
        return "mixed", 0.0
    return "other", 0.0


DOMAINS = ("hft", "fintech", "crypto", "web3", "igaming", "none")
TARGET_DOMAINS = ("hft", "fintech", "crypto", "web3")
# Bare "defi" also matches "definition" under prefix matching.
DOMAIN_MARKERS = {
    "hft": ("hft", "high-frequency", "high frequency", "algorithmic trading", "алготрейдинг", "алгоритмическая торговля", "quantitative trading", "quantitative trader", "quant trader", "quant developer", "quant researcher", "market making", "market maker", "маркет-мейкер", "маркетмейкер", "prop trading", "проп-трейдинг"),
    "fintech": ("fintech", "финтех", "payment provider", "payment processing", "payment gateway", "payments company", "payment system", "платежная система", "платёжная система", "платежный сервис", "платёжный сервис", "платежных систем", "платёжных систем", "эквайринг", "merchant acquiring", "neobank", "необанк"),
    "crypto": ("crypto", "крипт", "blockchain", "блокчейн", "bitcoin", "биткоин", "defi protocol", "nft", "cryptocurrency"),
    "web3": ("web3", "web 3.0", "smart contract", "смарт-контракт"),
    "igaming": ("igaming", "gambling", "гемблинг", "гэмблинг", "casino", "казино", "betting", "беттинг", "букмекер", "sportsbook"),
}


def domain_scores(posts: list[str]) -> dict[str, int]:
    return {domain: sum(any(_kw_hit(post, marker) for marker in markers) for post in posts)
            for domain, markers in DOMAIN_MARKERS.items()}


def classify_domain(posts: list[str], category: str | None = None, *,
                    min_hits: int = 2, min_share: float = 0.2) -> str:
    scores = domain_scores(posts)
    best = max(DOMAINS[:-1], key=scores.get)
    if posts and scores[best] >= min_hits and scores[best] / len(posts) >= min_share:
        return best
    return {"Криптовалюты": "crypto", "Букмекерство": "igaming"}.get(
        (category or "").strip(), "none")

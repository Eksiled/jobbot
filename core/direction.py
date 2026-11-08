"""Направление вакансий канала независимо от жанра и бизнес-домена."""
from __future__ import annotations

import re

from core.text_match import _kw_hit, kw_pattern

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

# Profile inference retains the original broad vocabulary and scoring.
PROFILE_MARKERS = MARKERS
POST_MARKERS = {
    **PROFILE_MARKERS,
    "hr": (
        "рекрутер", "рекрутёр", "по рекрутингу", "hr-менеджер", "hr менеджер",
        "hr-специалист", "hr специалист", "hr бизнес-партнер", "hr бизнес-партнёр",
        "hr-директор", "hr директор", "директор по персоналу", "руководитель hr",
        "менеджер по персоналу", "менеджер по подбору", "специалист по подбору",
        "подбор персонала", "сорсер", "hrbp", "hr generalist", "recruiter",
        "recruiting manager", "recruitment manager", "recruitment lead",
        "recruitment consultant", "recruitment specialist", "recruitment partner",
        "talent acquisition", "talent partner", "sourcer", "hrd",
        "hr manager", "hr business partner", "hr director", "head of hr",
        "head of people", "people partner", "human resources manager",
        "hr specialist", "hr coordinator",
    ),
    # Administrator is often the contact, but also a genuine vacancy title;
    # keep it and strip explicit contact context instead, as for account managers.
}

_CONTACT_CUE = re.compile(
    r'^\s*(?:связаться|свяжитесь|пишите|писать|напишите|обращайтесь|контакт\w*|'
    r'contacts?|dm|message|reach\s+out|write\s+to|send\s+(?:your\s+)?(?:cv|resume)|'
    r'отклики|резюме\s+присылайте|apply\s+via|по\s+(?:всем\s+)?вопросам)\b',
    re.IGNORECASE,
)
_CONTACT_ADDRESS = re.compile(
    r'(?<!\w)(?:https?://\S+|(?:www\.|t\.me/)\S+|'
    r'[\w.+-]+@[\w.-]+\.[a-zа-яё]{2,}|@[\w]+|'
    r'\+(?:[\s().-]*\d){7,})', re.IGNORECASE,
)
_HIRING_CUE = re.compile(
    r'\b(?:ищем|ищу|ищет|требуется|требуются|нужен|нужна|нужны|'
    r'ваканси\w*|позици\w*|приглашаем|в\s+команду|в\s+поиске|hiring|'
    r'we(?:\s+are|\x27re)\s+hiring|join\s+our\s+team|'
    r'looking\s+for|is\s+looking|open\s+(?:position|role)|job\s+title|position(?=\s*:)|'
    r'role(?=\s*:))\b', re.IGNORECASE,
)


_CONTACT_ROLES = sorted(
    (*POST_MARKERS['hr'], 'hr', 'account manager', 'admin', 'администратор', 'менеджер'),
    key=len, reverse=True,
)
_CONTACT_ROLE_ADDRESS = re.compile(
    r'(?<!\w)(?:(?:с|to|the|our|your|нашему|нашим)\s+)*'
    + '(?:' + '|'.join(kw_pattern(role).pattern for role in _CONTACT_ROLES) + ')'
    + r'\b\s*[:\-–—]\s*'
    + _CONTACT_ADDRESS.pattern,
    re.IGNORECASE,
)


def strip_contacts(text: str) -> str:
    """Remove contact-only segments and contact addresses from other segments."""
    parts = re.split(r'(\r?\n|(?<=[.!?;])(?=[^\S\r\n]))', text or '')
    for i in range(0, len(parts), 2):
        part = parts[i]
        if not _HIRING_CUE.search(part):
            if _CONTACT_CUE.match(part):
                parts[i] = ''
                continue
        for separator in re.finditer(r'[:,|–—]|\s+-\s+', part):
            cut = part[separator.end():]
            if _CONTACT_CUE.match(cut) and not _HIRING_CUE.search(cut):
                part = part[:separator.start()]
                break
        parts[i] = _CONTACT_ADDRESS.sub('', _CONTACT_ROLE_ADDRESS.sub('', part))
    return ''.join(parts)


def direction_hit_post(text: str, direction: str) -> bool:
    """Match a post using role markers after removing contact context."""
    return _direction_hit_body(strip_contacts(text), direction)


def _direction_hit_body(body: str, direction: str) -> bool:
    return any(_kw_hit(body, marker) for marker in POST_MARKERS[direction])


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


def _distinct_posts(posts: list[str]) -> list[str]:
    seen = set()
    distinct = []
    for post in posts:
        key = ' '.join(post.lower().split())
        if key not in seen:
            seen.add(key)
            distinct.append(post)
    return distinct


def direction_scores(posts: list[str]) -> dict[str, int]:
    """Считаем посты с маркером, а не повторения слова внутри одного поста."""
    posts = [strip_contacts(post) for post in _distinct_posts(posts)]
    return {
        direction: sum(_direction_hit_body(post, direction) for post in posts)
        for direction in POST_MARKERS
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
    posts = _distinct_posts(posts)
    return {domain: sum(any(_kw_hit(post, marker) for marker in markers) for post in posts)
            for domain, markers in DOMAIN_MARKERS.items()}


def classify_domain(posts: list[str], category: str | None = None, *,
                    min_hits: int = 2, min_share: float = 0.2) -> str:
    posts = _distinct_posts(posts)
    scores = domain_scores(posts)
    best = max(DOMAINS[:-1], key=scores.get)
    if posts and scores[best] >= min_hits and scores[best] / len(posts) >= min_share:
        return best
    return {"Криптовалюты": "crypto", "Букмекерство": "igaming"}.get(
        (category or "").strip(), "none")

"""Направление вакансий канала независимо от жанра и бизнес-домена."""
from __future__ import annotations

import logging
import re

from core.text_match import _kw_hit, kw_pattern

DIRECTIONS = (
    "hr", "engineering", "data", "product", "design", "marketing", "sales",
    "finance", "support_ops", "legal", "content", "customer_success", "security", "ops", "education", "mixed", "other",
)

DIRECTION_LABELS = {
    'hr': 'HR / рекрутинг', 'product': 'Продукт / проекты', 'engineering': 'Разработка',
    'data': 'Данные', 'design': 'Дизайн', 'marketing': 'Маркетинг', 'sales': 'Продажи',
    'finance': 'Финансы', 'support_ops': 'Поддержка / операции', 'mixed': 'Смешанные',
    'legal': 'Юристы', 'content': 'Контент / креатив', 'customer_success': 'Customer success',
    'security': 'Безопасность', 'ops': 'Администрирование / офис', 'education': 'Образование',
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
    "support_ops": ("customer support", "support specialist", "поддержка клиентов", "оператор поддержки", "support agent"),
    "legal": ("юрист", "lawyer", "legal counsel", "юрисконсульт", "attorney", "paralegal", "corporate lawyer"),
    "content": ("copywriter", "копирайтер", "content writer", "content editor", "copy editor", "video editor", "news editor", "managing editor", "editor-in-chief", "редактор", "сценарист", "videographer", "видеограф", "монтажер", "монтажёр", "illustrator", "иллюстратор", "контент-мейкер"),
    "customer_success": ("customer success", "client success", "customer success manager", "customer success менеджер"),
    "security": ("security engineer", "information security", "специалист по информационной безопасности", "pentester", "пентестер", "soc analyst", "appsec", "devsecops"),
    "ops": ("operations manager", "office manager", "администратор офиса", "администратор салона", "администратор ресепшн", "администратор клиники", "администратор магазина", "операционный менеджер", "офис менеджер", "executive assistant", "personal assistant", "ассистент руководителя", "office administrator"),
    "education": ("teacher", "преподаватель", "учитель", "tutor", "репетитор", "методист", "instructional designer", "curriculum"),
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


# 'mixed' matches a post of ANY concrete direction (aggregator tags like #удаленная_работа
# post vacancies of every role family) — the same union semantics as profile_word_sets.
_MIXED_POST_MARKERS = tuple(marker for markers in POST_MARKERS.values() for marker in markers)

_warned_markerless: set[str] = set()


def _direction_hit_body(body: str, direction: str) -> bool:
    if direction == "mixed":
        markers = _MIXED_POST_MARKERS
    else:
        markers = POST_MARKERS.get(direction)
        if markers is None:
            # Class B: a markerless direction (e.g. 'other') must not crash the tag run.
            if direction not in _warned_markerless:
                logging.getLogger(__name__).warning(
                    '[direction] no post markers for direction: %s', direction)
                _warned_markerless.add(direction)
            return False
    return any(_role_hit(body, marker) for marker in markers)


def _role_hit(text: str, marker: str) -> bool:
    if marker == "tutor":
        return bool(re.search(r'\btutor\b', text, re.IGNORECASE))
    return _kw_hit(text, marker)


def profile_direction(profile) -> str | None:
    explicit = getattr(profile, 'direction', '')
    if explicit in MARKERS:
        return explicit
    text = ' '.join([getattr(profile, 'headline', '') or '',
                     *(getattr(profile, 'target_roles', None) or [])])
    scores = {direction: sum(bool(_role_hit(text, marker)) for marker in markers)
              for direction, markers in MARKERS.items()}
    best = max(scores.values(), default=0)
    winners = [direction for direction, score in scores.items() if score == best]
    return winners[0] if best and len(winners) == 1 else None


_warned_no_directions = False


def active_directions(app) -> list[str]:
    global _warned_no_directions
    directions = []
    for profile in app.profiles.values() if app.profiles else [app.profile]:
        direction = profile_direction(profile)
        if direction and direction not in directions:
            directions.append(direction)
    if not directions and not _warned_no_directions:
        logging.getLogger(__name__).warning('[direction] no profile direction configured')
        _warned_no_directions = True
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


def apply_job_share(label: str, job_posts: int, total_posts: int, min_share: float) -> str:
    """Keep a direction only when enough distinct viewed posts are vacancies."""
    if total_posts == 0 or job_posts / total_posts < min_share:
        return "other"
    return label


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


# Business-sphere codes -> button labels of the onboarding step (#20, 15.11). The single table of codes:
# `DOMAINS` is derived from it ("none" = no sphere, never offered).
DOMAIN_LABELS = {
    "hft": "HFT / алготрейдинг", "fintech": "Финтех / платежи", "banking": "Банки / финсектор",
    "crypto": "Крипто", "web3": "Web3", "igaming": "iGaming / гемблинг",
    "edtech": "EdTech / образование", "healthtech": "HealthTech / медицина",
    "traveltech": "Путешествия / туризм", "proptech": "Недвижимость (PropTech)",
    "foodtech": "FoodTech / доставка еды", "hrtech": "HR Tech", "legaltech": "LegalTech",
    "adtech": "AdTech / реклама", "ecommerce": "E-commerce / ритейл", "gamedev": "Геймдев",
    "ai_ml": "AI / ML", "b2b_saas": "B2B SaaS", "marketplace": "Маркетплейсы",
    "logistics": "Логистика", "telecom": "Телеком", "cybersecurity": "Кибербезопасность",
    "govtech": "GovTech / госсектор", "media": "Медиа",
}
DOMAINS = (*DOMAIN_LABELS, "none")
# Bare "defi" also matches "definition" under prefix matching.
DOMAIN_MARKERS = {
    "hft": ("hft", "high-frequency", "high frequency", "algorithmic trading", "алготрейдинг", "алгоритмическая торговля", "quantitative trading", "quantitative trader", "quant trader", "quant developer", "quant researcher", "market making", "market maker", "маркет-мейкер", "маркетмейкер", "prop trading", "проп-трейдинг"),
    "fintech": ("fintech", "финтех", "payment provider", "payment processing", "payment gateway", "payments company", "payment system", "платежная система", "платёжная система", "платежный сервис", "платёжный сервис", "платежных систем", "платёжных систем", "эквайринг", "merchant acquiring", "neobank", "необанк"),
    "crypto": ("crypto", "крипт", "blockchain", "блокчейн", "bitcoin", "биткоин", "defi protocol", "nft", "cryptocurrency"),
    # Cyrillic non-final words take any ending, so a stem covers the declensions ("банковск сектор" =
    # банковский сектор / в банковском секторе).
    # Bank cards, bank transfers and "bank" as a payment channel do not make an employer a bank: only the
    # sector itself or a bank-type employer named as such.
    "banking": ("banking sector", "retail banking", "corporate banking", "investment banking", "investment bank",
                "commercial bank", "digital bank", "банковск сектор", "банковск сфер",
                "коммерческ банк", "инвестиционн банк", "розничн банк", "цифров банк"),
    "web3": ("web3", "web 3.0", "smart contract", "смарт-контракт"),
    "igaming": ("igaming", "gambling", "гемблинг", "гэмблинг", "casino", "казино", "betting", "беттинг", "букмекер", "sportsbook"),
    "edtech": ("edtech", "эдтех", "online school", "онлайн-школ", "образовательная платформа"),
    "healthtech": ("healthtech", "medtech", "телемедицин", "digital health"),
    # Avoid generic tourism and real-estate skills or roles.
    "traveltech": ("traveltech", "travel tech", "online travel agency", "booking platform", "туристическая компания", "туристическое агентство"),
    # A property mention alone does not identify a property business.
    "proptech": ("proptech", "real estate platform", "платформа недвижимости"),
    "foodtech": ("foodtech", "фудтех", "доставка еды", "food delivery"),
    # ATS is often a tool requirement, not the employer's product.
    "hrtech": ("hrtech", "hr tech", "hr-tech", "ats platform", "ats provider"),
    "legaltech": ("legaltech", "legal tech", "легалтех"),
    "adtech": ("adtech", "martech", "ad network", "рекламная сеть", "programmatic"),
    "ecommerce": ("e-commerce", "ecommerce", "интернет-магазин", "retail", "ритейл"),
    "gamedev": ("gamedev", "геймдев", "game studio", "игровая студия"),
    # AI skills and tools alone do not identify an AI company.
    "ai_ml": ("ai startup", "ai-стартап", "ai company", "ai-компания", "ai lab",
              "ai product company", "llm platform", "foundation model", "разработчик нейросетей",
              "ai-продукт", "ml-платформ", "computer vision company"),
    "b2b_saas": ("b2b saas", "saas"),
    # Sellers and marketplace managers are not necessarily marketplace operators.
    "marketplace": ("маркетплейс для", "наш маркетплейс", "marketplace platform", "marketplace company"),
    # Supply-chain and logistics skills occur outside logistics companies.
    "logistics": ("logistics company", "logistics provider", "логистическая компания", "delivery service", "служба доставки"),
    "telecom": ("telecom", "телеком", "оператор связи"),
    # Security roles and skills do not imply a security-product company.
    "cybersecurity": ("cybersecurity company", "cybersecurity platform", "infosec company", "компания по кибербезопасности", "платформа кибербезопасности"),
    # Government clients or experience do not imply a govtech company.
    "govtech": ("govtech", "government technology company", "платформа для госсектора"),
    # Bare медиа can describe a skill or role, including медиа-байера.
    "media": ("media company", "медийная компания", "медиа компания", "издательств", "newsroom"),
}

DOMAIN_SYNONYMS = {
    "crypto": "crypto", "крипт": "crypto", "криптовалют": "crypto",
    "fintech": "fintech", "финтех": "fintech",
    "banking": "banking", "банкинг": "banking", "банки": "banking", "банков": "banking", "банк": "banking",
    "bank": "banking", "banks": "banking", "финансов сектор": "banking", "финсектор": "banking",
    "financial sector": "banking", "hft": "hft", "high-frequency": "hft", "трейдинг": "hft",
    "web3": "web3", "блокчейн": "crypto", "blockchain": "crypto",
    "igaming": "igaming", "гемблинг": "igaming", "gambling": "igaming", "беттинг": "igaming", "betting": "igaming",
    "hr tech": "hrtech", "hrtech": "hrtech", "hr-tech": "hrtech", "recruitment automation": "hrtech",
    "ai": "ai_ml", "ai / automation": "ai_ml", "artificial intelligence": "ai_ml", "machine learning": "ai_ml", "ml": "ai_ml", "ии": "ai_ml",
    "b2b saas": "b2b_saas", "saas": "b2b_saas",
    "edtech": "edtech", "эдтех": "edtech", "healthtech": "healthtech", "medtech": "healthtech",
    "e-commerce": "ecommerce", "ecommerce": "ecommerce", "ритейл": "ecommerce", "retail": "ecommerce",
    "gamedev": "gamedev", "геймдев": "gamedev", "marketplace": "marketplace", "маркетплейс": "marketplace",
    "logistics": "logistics", "логистик": "logistics", "telecom": "telecom", "телеком": "telecom",
    "cybersecurity": "cybersecurity", "кибербезопасност": "cybersecurity", "govtech": "govtech",
    "media": "media", "медиа": "media", "adtech": "adtech", "martech": "adtech",
    "traveltech": "traveltech", "proptech": "proptech", "foodtech": "foodtech", "legaltech": "legaltech",
}


# Short words that must match as a whole word (their prefix form hits "банкет", "bankruptcy", "медиабайер").
_WHOLE_WORD_SYNONYMS = frozenset({"медиа", "банк", "bank"})


def map_target_domains(values: list[str]) -> tuple[list[str], list[str]]:
    """Map profile phrases to ordered, unique domain codes and unknown inputs.

    A value that is itself a domain code (what the onboarding buttons store) maps to that code.
    """
    codes, unknown = [], []
    for value in values:
        exact = value.strip().casefold() if isinstance(value, str) else ""
        if exact in DOMAIN_LABELS:
            if exact not in codes:
                codes.append(exact)
            continue
        matches = [(match.start(), index, code) for index, (phrase, code) in enumerate(DOMAIN_SYNONYMS.items())
                   if (match := (re.search(rf'\b{re.escape(phrase)}\b', value, re.IGNORECASE)
                                 if phrase in _WHOLE_WORD_SYNONYMS else kw_pattern(phrase).search(value)))]
        if not matches:
            unknown.append(value)
        for _, _, code in sorted(matches):
            if code not in codes:
                codes.append(code)
    return codes, unknown


def profile_target_domains(app) -> dict[str, list[str]]:
    """Collect ordered profile domain priorities by direction and across profiles."""
    result = {direction: [] for direction in active_directions(app)}
    result['mixed'] = []
    profiles = app.profiles.items() if app.profiles else [('default', app.profile)]
    for profile_name, profile in profiles:
        codes, unknown = map_target_domains(getattr(profile, 'target_domains', None) or [])
        for value in unknown:
            logging.getLogger(__name__).warning('[direction] target_domain не распознан: %r (profile %s)', value, profile_name)
        direction = profile_direction(profile)
        for bucket in dict.fromkeys((direction, 'mixed')):
            if bucket in result:
                result[bucket].extend(code for code in codes if code not in result[bucket])
    return result


def profile_word_sets(app) -> dict[str, list[str]]:
    """Profile words (`target_roles` + `filter_keywords`) by direction; 'mixed' = union
    over all profiles with a direction. Deduped case-insensitively, blanks dropped."""
    result = {direction: [] for direction in active_directions(app)}
    result['mixed'] = []
    profiles = app.profiles.values() if app.profiles else [app.profile]
    for profile in profiles:
        direction = profile_direction(profile)
        if direction is None:
            continue
        words = [*(getattr(profile, 'target_roles', None) or []),
                 *(getattr(profile, 'filter_keywords', None) or [])]
        for bucket in dict.fromkeys((direction, 'mixed')):
            if bucket not in result:
                continue
            known = {word.lower() for word in result[bucket]}
            for word in words:
                word = (word or '').strip() if isinstance(word, str) else ''
                if word and word.lower() not in known:
                    result[bucket].append(word)
                    known.add(word.lower())
    return result


def domain_scores(posts: list[str]) -> dict[str, int]:
    posts = _distinct_posts(posts)
    return {domain: sum(any(_kw_hit(post, marker) for marker in markers)
                        for post in posts)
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

"""Чистые функции фильтрации (без сети/Telethon) — удобно тестировать.

keyword_match — быстрый первый этап (ключевые слова + стоп-слова).
extract_contact — извлечение контакта рекрутера (для Части 3).
"""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

# @username (Telegram: 5-32 символа, начинается с буквы)
_RE_USERNAME = re.compile(r"(?<![\w@])@([A-Za-z][A-Za-z0-9_]{3,31})")
# Совпадает с проверкой target_username в outreach: только полный username.
_RE_APPLY_USERNAME = re.compile(r"(?<![\w@])@[A-Za-z][A-Za-z0-9_]{4,31}(?![\w])")
# t.me/xxx и telegram.me/xxx
_RE_TME = re.compile(r"(?:https?://)?(?:t|telegram)\.me/([A-Za-z0-9_+/]+)", re.I)
# телефон в международном/городском формате
_RE_PHONE = re.compile(r"(?<!\w)\+?\d[\d\-\s()]{7,}\d(?!\w)")


def kw_pattern(kw: str) -> re.Pattern[str]:
    r"""Ключевое слово как префикс слова: \bрекрут\w* ловит рекрутер/рекрутинг,
    \bhr\w* ловит HR/HRBP/HRD, но НЕ 'through'/'hryvnia' (нет границы слова перед
    'hr'). В фразах суффикс допускается у последнего слова и у нефинальных
    кириллических слов для склонений. Английские нефинальные слова (ta, of)
    совпадают точно: например, 'ta manager' не ловит 'task manager'."""
    tokens = kw.split()
    parts = []
    for i, token in enumerate(tokens):
        is_last = i == len(tokens) - 1
        suffix = r"\w*" if is_last or re.search(r"[а-яё]", token, re.IGNORECASE) else ""
        parts.append(re.escape(token) + suffix)
    pattern = r"\b" + r"\s+".join(parts)
    return re.compile(pattern, re.IGNORECASE | re.UNICODE)


def _kw_hit(text: str, kw: str) -> bool:
    return kw_pattern(kw).search(text) is not None


def keyword_match(
    text: str, keywords: list[str], stop_words: list[str]
) -> tuple[str, list[str], str]:
    """Первый этап фильтра.

    Возвращает (decision, matched, reason):
      decision = "pass"   — есть ключевое слово (или список ключей пуст)
      decision = "reject" — стоп-слово или ни одного ключа

    Стоп-слова — простая подстрока (точные фразы/хэштеги).
    Ключевые слова — по границе слова + суффикс (см. _kw_hit).
    """
    low = text.lower()
    for sw in stop_words:
        if sw and sw.lower() in low:
            return "reject", [], f"стоп-слово: {sw}"
    # для матча ключей убираем @упоминания — это контакты, а не описание роли
    # (иначе DevOps-вакансия с «@recruiterAndrey» ловится на 'recruit')
    text_for_kw = re.sub(r"@\w+", " ", text)
    matched = [kw for kw in keywords if kw and _kw_hit(text_for_kw, kw)]
    if keywords and not matched:
        return "reject", [], "нет ключевых слов"
    return "pass", matched, ""


# Формат работы
_RE_REMOTE = re.compile(
    r"удал[её]н|дистанционн|\bremote\b|work from home|\bwfh\b|из любой точки|"
    r"remote[\s-]?first|fully remote|100%\s*remote|можно из дома|work from anywhere",
    re.I,
)
_RE_HYBRID = re.compile(r"гибрид|hybrid", re.I)
_RE_ONSITE = re.compile(
    r"on[\s-]?site|онсайт|в офисе|из офиса|только офис|office only|офисный формат|"
    r"работа в офис|полный офис|office[- ]based", re.I
)
# Релокация/переезд предлагаются — для кандидата, открытого к переезду, это «оставить».
_RE_RELOC = re.compile(
    r"релокац|relocation|релокейт|оплат\w*\s+переезд|помощ\w*\s+с\s+переезд|"
    r"визов\w*\s+поддержк|work\s+permit|вид на жительство|переезд за счёт", re.I
)


def work_format(text: str) -> str:
    """Грубая эвристика формата: remote / hybrid / onsite / unclear.
    Remote имеет приоритет (если есть явный сигнал удалёнки — это remote,
    даже если упомянут офис как адрес компании)."""
    if _RE_REMOTE.search(text):
        return "remote"
    if _RE_HYBRID.search(text):
        return "hybrid"
    if _RE_ONSITE.search(text):
        return "onsite"
    return "unclear"


def has_relocation(text: str) -> bool:
    """Предлагается ли релокация/переезд (рескью-сигнал для офисных вакансий)."""
    return _RE_RELOC.search(text) is not None


def _telegram_url_contact(url: str) -> str | None:
    # Контакт может находиться только в URL скрытой гиперссылки.
    try:
        parsed = urlsplit(url if "://" in url else "https://" + url)
    except ValueError:
        return None
    if parsed.scheme.lower() == "tg" and parsed.netloc.lower() == "resolve":
        handle = parse_qs(parsed.query).get("domain", [""])[0]
    elif parsed.scheme.lower() in {"http", "https"} and parsed.netloc.lower() in {"t.me", "telegram.me"}:
        handle = parsed.path.lstrip("/").split("/", 1)[0]
    else:
        return None
    reserved = {"joinchat", "s", "share", "addstickers", "addemoji", "proxy", "socks", "iv", "bg", "c"}
    if handle.lower() in reserved or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", handle):
        return None
    return "@" + handle


def first_telegram_contact(urls: list[str], exclude: str | None = None) -> str | None:
    # fallback-контакт из скрытой гиперссылки, когда обычный контакт не найден.
    for url in urls:
        contact = _telegram_url_contact(url)
        if contact and (exclude is None or contact[1:].lower() != exclude.lower()):
            return contact
    return None


def extract_contact(text: str) -> str | None:
    """Достаём контакт рекрутера: @username, t.me-ссылку, телефон.

    Возвращает строку найденных контактов (через ', '), без дублей, максимум 3.
    None — если ничего не нашли.
    """
    found: list[str] = []

    for m in _RE_USERNAME.finditer(text):
        found.append("@" + m.group(1))
    for m in _RE_TME.finditer(text):
        tail = m.group(1)
        # t.me/+invite и t.me/joinchat — не контакт человека, пропускаем
        if tail.startswith("+") or tail.lower().startswith("joinchat"):
            continue
        cand = "@" + tail
        if cand not in found:
            found.append(cand)
    for m in _RE_PHONE.finditer(text):
        phone = re.sub(r"[\s()\-]", "", m.group(0))
        if len(re.sub(r"\D", "", phone)) >= 9:  # отсекаем слишком короткие числа
            found.append(phone)

    # дедуп с сохранением порядка
    seen: set[str] = set()
    uniq = [x for x in found if not (x in seen or seen.add(x))]
    return ", ".join(uniq[:3]) if uniq else None


_RE_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_RE_URL = re.compile(r"https?://[^\s)>\]\"']+")


def extract_emails(text: str) -> list[str]:
    seen: set[str] = set()
    return [e for e in _RE_EMAIL.findall(text) if not (e in seen or seen.add(e))]


def extract_urls(text: str) -> list[str]:
    seen: set[str] = set()
    out = []
    for u in _RE_URL.findall(text):
        u = u.rstrip(".,;")
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def classify_apply(text: str, tg_contact: str | None) -> tuple[str, str | None]:
    """Определяет основной канал отклика и цель.

    Возвращает (apply_method, apply_target):
      telegram / hh / linkedin / email / site / phone / none
    Приоритет: telegram-контакт -> HH -> LinkedIn -> email -> сайт -> телефон.
    (Выбран под job-seeker: прямой контакт рекрутера предпочтительнее формы.)
    """
    urls = extract_urls(text)
    emails = extract_emails(text)
    hh = next((u for u in urls if "hh.ru" in u or "hh.kz" in u or "headhunter" in u), None)
    li = next((u for u in urls if "linkedin.com" in u), None)
    site = next(
        (u for u in urls
         if not any(s in u for s in ("t.me/", "telegram.me/", "hh.ru", "hh.kz",
                                     "headhunter", "linkedin.com"))),
        None,
    )
    if _RE_APPLY_USERNAME.search(tg_contact or ""):
        return "telegram", tg_contact
    if hh:
        return "hh", hh
    if li:
        return "linkedin", li
    if emails:
        return "email", emails[0]
    if site:
        return "site", site
    phone = _RE_PHONE.search(tg_contact or "")
    if phone:
        return "phone", tg_contact
    return "none", None

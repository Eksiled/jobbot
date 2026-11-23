"""Чистые функции фильтрации (без сети/Telethon) — удобно тестировать.

keyword_match — быстрый первый этап (ключевые слова + стоп-слова).
extract_contact — извлечение контакта рекрутера (для Части 3).
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

from core.catalog import job_signal
from core.relocation import has_relocation as has_relocation
from core.relocation import work_format as work_format
from core.text_match import _kw_hit as _kw_hit
from core.text_match import first_forbidden
from core.text_match import kw_pattern as kw_pattern

NO_PROFILE_KEYWORDS_REASON = "нет ключевых слов профиля"
TG_NO_KEYWORDS_REASON = "в посте нет ключевых слов профиля"


@dataclass(frozen=True)
class ProfileGateResult:
    """Итог keyword-гейта по профилям (чистый, без I/O).

    profiles — ключи прошедших профилей (в порядке mapping); matched — объединение
    совпавших ключей прошедших профилей (без дублей); stop_word — сработавшее
    глобальное стоп-слово ("" если нет); excluded — профиль -> сработавшее слово
    role_exclude; reason — причина отказа
    ("" если прошёл хотя бы один профиль)."""
    profiles: tuple[str, ...] = ()
    matched: tuple[str, ...] = ()
    stop_word: str = ""
    excluded: dict = field(default_factory=dict)
    reason: str = ""

    @property
    def passed(self) -> bool:
        return bool(self.profiles)


def _profile_list(profile, name: str) -> list[str]:
    value = getattr(profile, name, None) or []
    if isinstance(value, str):
        value = [value]
    return [str(item) for item in value if isinstance(item, str) and item.strip()]


def profile_filter_keywords(profile) -> list[str]:
    return _profile_list(profile, "filter_keywords")


def profile_role_exclude(profile) -> list[str]:
    return _profile_list(profile, "role_exclude")


def profiles_with_keywords(profiles: Mapping) -> dict:
    """Профили с непустыми filter_keywords (без ключей профиль неполный и ничего не пропускает)."""
    return {key: p for key, p in (profiles or {}).items() if profile_filter_keywords(p)}


def union_keywords(profiles: Mapping) -> list[str]:
    """Объединение filter_keywords всех профилей (порядок первого появления, без дублей)."""
    out: list[str] = []
    seen: set[str] = set()
    for profile in (profiles or {}).values():
        for kw in profile_filter_keywords(profile):
            low = kw.lower()
            if low not in seen:
                seen.add(low)
                out.append(kw)
    return out


def profile_keyword_gate(text: str, profiles: Mapping, stop_words, negation) -> ProfileGateResult:
    """Keyword-гейт по профилям: текст проходит, если проходит ХОТЯ БЫ ДЛЯ ОДНОГО
    профиля — есть ключ из его filter_keywords И нет слова из его role_exclude.
    Профиль с пустыми filter_keywords ничего не пропускает (он неполный).
    Глобальные стоп-слова отклоняют для всех. Стоп-слова и role_exclude —
    запрещающие слова: core.text_match.first_forbidden (граница слова + отрицание,
    #158: «без массового подбора» — не отказ); ключи — по границе слова (_kw_hit).
    negation — правила отрицания из конфига (tg_monitor.filter.negation), обязательны."""
    sw = first_forbidden(text or "", stop_words, negation)
    if sw is not None:
        return ProfileGateResult(stop_word=sw, reason=f"стоп-слово: {sw}")
    # @упоминания — контакты, а не описание роли (как в keyword_match)
    text_for_kw = re.sub(r"@\w+", " ", text or "")
    passed: list[str] = []
    matched: list[str] = []
    excluded: dict = {}
    excluded_with_hit = None
    for key, profile in (profiles or {}).items():
        keywords = profile_filter_keywords(profile)
        hits = [kw for kw in keywords if _kw_hit(text_for_kw, kw)]
        bad = first_forbidden(text_for_kw, profile_role_exclude(profile), negation)
        if bad is not None:
            excluded[key] = bad
            if hits and excluded_with_hit is None:
                excluded_with_hit = bad
            continue
        if not hits:
            continue
        passed.append(key)
        for kw in hits:
            if kw not in matched:
                matched.append(kw)
    if passed:
        return ProfileGateResult(profiles=tuple(passed), matched=tuple(matched), excluded=excluded)
    if excluded_with_hit is not None:
        return ProfileGateResult(excluded=excluded,
                                 reason=f"role_exclude: {excluded_with_hit}")
    return ProfileGateResult(excluded=excluded, reason=NO_PROFILE_KEYWORDS_REASON)


def gate_eligible_profiles(text: str, profiles: Mapping, stop_words, *, llm_without_keywords: bool,
                           negation) -> dict:
    """Profiles eligible for classification and scoring under the keyword gate."""
    gate = profile_keyword_gate(text, profiles, stop_words, negation)
    return eligible_from_gate(gate, profiles, llm_without_keywords=llm_without_keywords)


def eligible_from_gate(gate: ProfileGateResult, profiles: Mapping, *, llm_without_keywords: bool) -> dict:
    if gate.stop_word:
        return {}
    if gate.passed:
        return {key: profiles[key] for key in gate.profiles}
    if llm_without_keywords:
        return {key: p for key, p in profiles_with_keywords(profiles).items()
                if key not in gate.excluded}
    return {}


def generic_vacancy(text, filter_cfg, profiles: Mapping) -> bool:
    """Generic-гейт (discovery/прунинг/pull/post_search): ключ ЛЮБОГО профиля
    (объединение filter_keywords), глобальные стоп-слова и job_signal >= 1.
    role_exclude сюда не входит. Нет ни одного ключа у профилей -> False."""
    keywords = union_keywords(profiles)
    if not keywords:
        return False
    return (keyword_match(text, keywords, filter_cfg.stop_words, filter_cfg.negation)[0] == 'pass'
            and job_signal(text) >= 1)

# @username (Telegram: 5-32 символа, начинается с буквы)
_RE_USERNAME = re.compile(r"(?<![\w@])@([A-Za-z][A-Za-z0-9_]{3,31})")
# Совпадает с проверкой target_username в outreach: только полный username.
_RE_APPLY_USERNAME = re.compile(r"(?<![\w@])@[A-Za-z][A-Za-z0-9_]{4,31}(?![\w])")
# t.me/xxx и telegram.me/xxx
_RE_TME = re.compile(r"(?:https?://)?(?:t|telegram)\.me/([A-Za-z0-9_+/]+)", re.I)
# телефон в международном/городском формате
_RE_PHONE = re.compile(r"(?<!\w)\+?\d[\d\-\s()]{7,}\d(?!\w)")


def keyword_match(
    text: str, keywords: list[str], stop_words: list[str], negation
) -> tuple[str, list[str], str]:
    """Первый этап фильтра.

    Возвращает (decision, matched, reason):
      decision = "pass"   — есть ключевое слово (или список ключей пуст)
      decision = "reject" — стоп-слово или ни одного ключа

    Стоп-слова — запрещающие слова (first_forbidden: граница слова, хэштеги,
    отрицание «без вебинаров» — не отказ, #158).
    Ключевые слова — по границе слова + суффикс (см. _kw_hit).
    """
    sw = first_forbidden(text, stop_words, negation)
    if sw is not None:
        return "reject", [], f"стоп-слово: {sw}"
    # для матча ключей убираем @упоминания — это контакты, а не описание роли
    # (иначе DevOps-вакансия с «@recruiterAndrey» ловится на 'recruit')
    text_for_kw = re.sub(r"@\w+", " ", text)
    matched = [kw for kw in keywords if kw and _kw_hit(text_for_kw, kw)]
    if keywords and not matched:
        return "reject", [], "нет ключевых слов"
    return "pass", matched, ""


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
_RE_PROMO_ADMIN = re.compile(r"\b(?:реклам\w*|сотрудничеств\w*|ads|advertising|advertise|admin)\b", re.I)
_RE_URL = re.compile(r"https?://[^\s)>\]\"']+")
_RE_BARE_TME_URL = re.compile(r"(?:t|telegram)\.me/[^\s)>\]\"']+", re.I)
_RE_APPLY_CTA = re.compile(
    r"\b(?:напиш\w*|пиш\w*|контакт\w*|резюме|отклик\w*|связ\w*|обращ\w*|"
    r"apply\w*|write\w*|contact\w*|send\w*|resume\w*|dm|cv|interested|message)\b",
    re.I,
)
_APPLY_CTA_SYMBOLS = ("📩", "✉")
APPLY_TAIL_LINES = 2
APPLY_CTA_LOOKBACK_LINES = 3


def _is_promo_admin_line(line: str) -> bool:
    for pattern in (_RE_EMAIL, _RE_URL, _RE_BARE_TME_URL, _RE_USERNAME):
        line = pattern.sub(" ", line)
    return bool(_RE_PROMO_ADMIN.search(line))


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


def _telegram_contacts_only_in_tail(text: str) -> bool:
    """Определяет промо-контакт в хвосте без призыва к отклику и почты рядом."""
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) <= APPLY_TAIL_LINES:
        return False
    body = "\n".join(lines[:-APPLY_TAIL_LINES])

    def has_contact(part: str, *, include_posts: bool = True) -> bool:
        return bool(_RE_APPLY_USERNAME.search(part)) or any(
            not m.group(1).startswith("+") and not m.group(1).lower().startswith("joinchat")
            and (include_posts or not (
                len(m.group(1).split("/")) >= 2
                and m.group(1).split("/")[1].isdigit()
            ))
            for m in _RE_TME.finditer(part)
        )

    tail = "\n".join(line for line in lines[-APPLY_TAIL_LINES:] if not _is_promo_admin_line(line))
    if _RE_EMAIL.search(tail) and has_contact(tail, include_posts=False):
        return False

    def strip_contacts(line: str, *, strip_urls: bool = False) -> str:
        if strip_urls:
            line = _RE_BARE_TME_URL.sub("", _RE_URL.sub("", line))
        without_tme = _RE_TME.sub(
            lambda m: m.group(0) if m.group(1).startswith("+")
            or m.group(1).lower().startswith("joinchat") else "",
            line,
        )
        return _RE_APPLY_USERNAME.sub("", without_tme)

    def has_cta(index: int) -> bool:
        # Проверяем строку контакта и до трёх предыдущих непустых строк.
        for i in range(index, max(-1, index - APPLY_CTA_LOOKBACK_LINES - 1), -1):
            without_urls = strip_contacts(lines[i], strip_urls=True)
            if _RE_APPLY_CTA.search(without_urls) or any(
                symbol in without_urls for symbol in _APPLY_CTA_SYMBOLS
            ):
                return True
            if re.search(r"\w", strip_contacts(lines[i])):
                break
        return False

    contact_indexes = [i for i in range(len(lines) - APPLY_TAIL_LINES, len(lines))
                       if has_contact(lines[i])]
    return not has_contact(body) and bool(contact_indexes) and not any(
        has_cta(i) for i in contact_indexes
    )


def classify_apply(
    text: str, tg_contact: str | None, *, body_text: str | None = None,
) -> tuple[str, str | None]:
    """Определяет основной канал отклика и цель.

    Возвращает (apply_method, apply_target):
      telegram / hh / linkedin / email / site / phone / none
    Приоритет: telegram-контакт -> HH -> LinkedIn -> email -> сайт -> телефон.
    (Выбран под job-seeker: прямой контакт рекрутера предпочтительнее формы.)
    Промо-контакт в хвосте уступает ссылке или почте при наличии ссылки.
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
    if (_RE_APPLY_USERNAME.search(tg_contact or "") or _RE_TME.search(tg_contact or "")):
        if (hh or li or site) and _telegram_contacts_only_in_tail(
            text if body_text is None else body_text,
        ):
            if hh:
                return "hh", hh
            if li:
                return "linkedin", li
            apply_emails = extract_emails("\n".join(
                line for line in text.splitlines() if not _is_promo_admin_line(line)
            ))
            if apply_emails:
                return "email", apply_emails[0]
            return "site", site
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

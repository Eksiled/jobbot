"""Парсинг HH: построение URL поиска, сбор карточек выдачи, текст вакансии.

Селекторы — в part_hh/selectors.yaml (HH меняет вёрстку, чинить там).
Детект капчи/блокировки — чтобы бот остановился и позвал владельца.
"""
from __future__ import annotations

import re
from datetime import UTC
from urllib.parse import urlencode

_RE_VAC_ID = re.compile(r"/vacancy/(\d+)")

# Селекторы карточек/полей (актуальные на HH, подтверждены на живой выдаче).
SEL_CARD = "[data-qa='vacancy-serp__vacancy']"
SEL_TITLE = "[data-qa='serp-item__title']"
SEL_EMPLOYER = "[data-qa='vacancy-serp__vacancy-employer']"
SEL_DESCRIPTION = "[data-qa='vacancy-description']"
SEL_VAC_TITLE = "[data-qa='vacancy-title']"
SEL_VAC_COMPANY = "[data-qa='vacancy-company-name']"

_CAPTCHA_MARKERS = ("подтвердите, что вы не робот", "вы не робот",
                    "подозрительная активность", "необычную активность",
                    "доступ ограничен", "ошибка доступа", "are you a robot")


class HHBlocked(RuntimeError):
    """HH явно запросил проверку или вход."""


class HHLoggedOut(HHBlocked):
    """Частный случай: сессия разлогинена (редирект на вход) — нужен перелогин, а не капча.
    Подкласс HHBlocked: существующие `except HHBlocked` ловят как фолбэк, но специфичный
    `except HHLoggedOut` (раньше в цепочке) роутит на report_relogin."""


def is_login_redirect(url: str | None) -> bool:
    """URL указывает на страницу входа HH (редирект разлогиненного). Единая точка истины."""
    return "/account/login" in (url or "").lower()


def blocked_content(url: str, body: str) -> bool:
    url, body = (url or "").lower(), (body or "").lower()
    if re.search(r"(?:^|[/_.?=&-])(?:captcha|challenge)(?:$|[/_.?=&-])", url):
        return True
    if "/account/login" in url:
        return True
    return (any(marker in body for marker in _CAPTCHA_MARKERS)
            or bool(re.search(r"(?m)^[^\S\n]*(?:ошибка\s+|error\s+)?403\b[^\n]*\b(?:forbidden\b|доступ\w*|запрещ\w*)", body)))


def build_search_url(base_url: str, search) -> str:
    params: dict = {}
    if getattr(search, "text", ""):
        params["text"] = search.text          # пустой текст не добавляем (шумит)
    if search.area is not None:
        params["area"] = search.area
    # professional_role — повторяемый параметр (список ID ролей HH): точный фильтр
    # «рекрутер/HR» вместо текстового поиска, который ловит «подбор автомобилей» и пр.
    roles = getattr(search, "professional_role", None) or []
    if roles:
        params["professional_role"] = list(roles)
    for key in ("salary", "experience", "employment", "schedule", "order_by"):
        val = getattr(search, key, None)
        if val:
            params[key] = val
    params.update(search.extra_params or {})   # extra_params может переопределить order_by
    # doseq=True -> список раскрывается в повторяющиеся &professional_role=...
    return base_url.rstrip("/") + "/search/vacancy?" + urlencode(params, doseq=True)


def vacancy_id(href: str | None) -> str | None:
    m = _RE_VAC_ID.search(href or "")
    return m.group(1) if m else None


async def is_blocked(page) -> bool:
    """Капча/челлендж/разлогин — признак, что надо остановиться."""
    try:
        url = (page.url or "").lower()
        if blocked_content(url, ""):
            return True
        body = (await page.locator("body").inner_text(timeout=5000)).lower()
        return blocked_content(url, body)
    except Exception:
        return False


async def collect_vacancies(page, base_url: str, search) -> list[dict]:
    """Собрать карточки выдачи -> [{id, title, company, url}]."""
    url = build_search_url(base_url, search)
    await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    await page.wait_for_timeout(2500)

    if is_login_redirect(page.url):
        raise HHLoggedOut("HH редиректнул на вход — сессия разлогинена")
    if await is_blocked(page):
        raise HHBlocked("HH показал капчу/логин — остановка")

    out: list[dict] = []
    cards = page.locator(SEL_CARD)
    n = await cards.count()
    for i in range(n):
        card = cards.nth(i)
        link = card.locator(SEL_TITLE).first
        if await link.count() == 0:
            continue
        href = await link.get_attribute("href")
        vid = vacancy_id(href)
        if not vid:
            continue
        title = (await link.inner_text()).strip()
        emp = card.locator(SEL_EMPLOYER)
        company = (await emp.first.inner_text()).strip() if await emp.count() else ""
        out.append({"id": vid, "title": title, "company": company,
                    # Use a canonical HH URL; never navigate to an arbitrary href
                    # found in page content, even if it happens to contain /vacancy/<id>.
                    "url": f"{base_url.rstrip('/')}/vacancy/{vid}"})
    return out


async def fetch_vacancy_text(page, url: str) -> str:
    """Открыть страницу вакансии и вернуть текст описания."""
    await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    await page.wait_for_timeout(1800)
    if is_login_redirect(page.url):
        raise HHLoggedOut("HH редиректнул на вход — сессия разлогинена")
    if await is_blocked(page):
        raise HHBlocked("HH показал капчу на странице вакансии — остановка")
    desc = page.locator(SEL_DESCRIPTION)
    if await desc.count():
        return (await desc.first.inner_text()).strip()
    # запасной вариант — весь основной текст
    try:
        return (await page.locator("main, body").first.inner_text()).strip()[:6000]
    except Exception:
        return ""


async def parse_published_at(page) -> str | None:
    """Дата публикации с УЖЕ открытой страницы вакансии → ISO-строка (UTC) или None.
    Источники по надёжности: JSON-LD datePosted → <time datetime> → видимый текст
    «Вакансия опубликована …». Разбор строк — чистый parse_hh_date (тестируемо)."""
    from part_hh.ranking import parse_hh_date
    try:
        data = await page.evaluate(
            r"""() => {
                const out = {ld: null, time: null, text: null};
                for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
                    try { const j = JSON.parse(s.textContent);
                          if (j && j.datePosted) { out.ld = j.datePosted; break; } } catch(e) {}
                }
                const t = document.querySelector('time[datetime]');
                if (t) out.time = t.getAttribute('datetime');
                const m = (document.body.innerText || '').match(/Вакансия опубликована[^\n]{0,60}/);
                if (m) out.text = m[0];
                return out;
            }""")
    except Exception:
        return None
    dt = parse_hh_date(data.get("ld"), data.get("time"), data.get("text"))
    if dt is None:
        return None
    return dt.astimezone(UTC).isoformat()

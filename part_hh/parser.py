"""Парсинг HH: построение URL поиска, сбор карточек выдачи, текст вакансии.

Селекторы — в part_hh/selectors.yaml (HH меняет вёрстку, чинить там).
Детект капчи/блокировки — чтобы бот остановился и позвал владельца.
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
from datetime import UTC
from urllib.parse import urlencode

_RE_VAC_ID = re.compile(r"/vacancy/(\d+)")
_RE_RESUME_ID = re.compile(r"/resume/([0-9a-f]{38,40})")

# Селекторы карточек/полей (актуальные на HH, подтверждены на живой выдаче).
SEL_CARD = "[data-qa='vacancy-serp__vacancy']"
SEL_TITLE = "[data-qa='serp-item__title']"
SEL_EMPLOYER = "[data-qa='vacancy-serp__vacancy-employer']"
SEL_DESCRIPTION = "[data-qa='vacancy-description']"
SEL_VAC_TITLE = "[data-qa='vacancy-title']"
SEL_VAC_COMPANY = "[data-qa='vacancy-company-name']"
CAPTCHA_SELECTORS = ('[data-qa*="captcha"], form[action*="captcha"], '
                     'iframe[src*="smartcaptcha"], iframe[src*="captcha-api.yandex"], '
                     '[class*="smart-captcha"]')

_STRONG_MARKERS = ("подтвердите, что вы не робот", "вы не робот", "are you a robot")
_WEAK_MARKERS = ("я не робот", "подозрительная активность", "необычную активность",
                 "доступ ограничен", "ошибка доступа")


def _has_marker(text: str, markers: tuple[str, ...]) -> bool:
    return any(re.search(r"(?<!\w)" + re.escape(marker) + r"(?!\w)", text, re.IGNORECASE)
               for marker in markers)


class HHBlocked(RuntimeError):
    """HH явно запросил проверку или вход."""


class HHCheckUnknown(RuntimeError):
    """Не удалось определить состояние блокировки HH."""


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
    return (_has_marker(body, _STRONG_MARKERS + _WEAK_MARKERS)
            or bool(re.search(r"(?m)^[^\S\n]*(?:ошибка\s+|error\s+)?403\b[^\n]*\b(?:forbidden\b|доступ\w*|запрещ\w*)", body)))


def build_search_url(base_url: str, search, page: int = 0) -> str:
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
    params.pop("page", None)
    if page:
        params["page"] = page
    # doseq=True -> список раскрывается в повторяющиеся &professional_role=...
    return base_url.rstrip("/") + "/search/vacancy?" + urlencode(params, doseq=True)


def vacancy_id(href: str | None) -> str | None:
    m = _RE_VAC_ID.search(href or "")
    return m.group(1) if m else None


async def read_vacancy_header(page) -> tuple[str, str]:
    values = []
    for selector in (SEL_VAC_TITLE, SEL_VAC_COMPANY):
        element = page.locator(selector)
        values.append((await element.first.inner_text()).strip() if await element.count() else "")
    return tuple(values)


async def is_blocked(page) -> bool | None:
    """Капча/челлендж/разлогин; None означает ошибку проверки."""
    try:
        url = (page.url or "").lower()
        if blocked_content(url, ""):
            return True
        challenges = page.locator(CAPTCHA_SELECTORS)
        for i in range(await challenges.count()):
            if await challenges.nth(i).is_visible():
                return True
        body = await page.locator("body").inner_text(timeout=5000)
        if _has_marker(body, _STRONG_MARKERS):
            return True
        if await page.locator(SEL_VAC_TITLE).count():
            headings = await page.locator('title, h1').all_text_contents()
            return blocked_content(url, '\n'.join(headings))
        return blocked_content(url, body)
    except Exception:
        logging.getLogger(__name__).warning("HH block check failed", exc_info=True)
        return None


async def _goto_guarded(page, url, *, wait_ms, block_msg):
    await page.goto(url, wait_until='domcontentloaded', timeout=60000)
    await page.wait_for_timeout(wait_ms)
    if is_login_redirect(page.url):
        raise HHLoggedOut("HH редиректнул на вход — сессия разлогинена")
    block_state = await is_blocked(page)
    if block_state is None:
        raise HHCheckUnknown("HH block state unknown; skip this run")
    if block_state:
        raise HHBlocked(block_msg)


async def collect_resume_ids(page, base_url: str) -> list[tuple[str, str]]:
    await _goto_guarded(page, base_url.rstrip('/') + '/applicant/resumes', wait_ms=2000,
                        block_msg='HH показал капчу/логин — остановка')
    result = []
    links = page.locator('a[href*="/resume/"]')
    for i in range(await links.count()):
        link = links.nth(i)
        match = _RE_RESUME_ID.search(await link.get_attribute('href') or '')
        if not match:
            continue
        title_element = link.locator('[data-qa="resume-title"]')
        title = (await title_element.first.inner_text() if await title_element.count()
                 else await link.inner_text()).strip()
        if title:
            result.append((title, match.group(1)))
    return result


def page_stop_reason(pages_read: int, page_ids: list[str], seen_ids: set[str] | frozenset[str],
                     *, max_pages: int, stop_seen_share: float) -> str | None:
    """Определить, нужно ли остановить чтение выдачи."""
    ids = set(page_ids)
    if not ids:
        return "empty"
    if len(ids & seen_ids) / len(ids) >= stop_seen_share:
        return "seen"
    if pages_read >= max_pages:
        return "max_pages"
    return None


async def _read_vacancy_cards(page, base_url: str) -> list[dict]:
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


async def collect_vacancies(page, base_url: str, search, *, is_seen=None, max_pages: int = 1,
                            page_delay=(0, 0), stop_seen_share: float = 1.0,
                            sleep=asyncio.sleep, stats: dict | None = None) -> list[dict]:
    """Собрать карточки страниц выдачи без повторяющихся вакансий."""
    out: list[dict] = []
    collected_ids: set[str] = set()
    known_ids: set[str] = set()
    pages_read = 0
    while True:
        url = build_search_url(base_url, search, page=pages_read)
        try:
            await _goto_guarded(page, url, wait_ms=2500, block_msg='HH показал капчу/логин — остановка')
        except (HHBlocked, HHCheckUnknown) as exc:
            if pages_read:
                exc.collected = out
                reason = ('logged_out' if isinstance(exc, HHLoggedOut) else
                          'captcha' if isinstance(exc, HHBlocked) else 'unknown')
                if stats is not None:
                    stats.update(pages=pages_read, cards=len(out), new=len(out) - len(known_ids), stop=reason)
                logging.getLogger('jobbot').info(
                    '[part_hh] выдача: страниц %d, карточек %d, новых %d, стоп: %s',
                    pages_read, len(out), len(out) - len(known_ids), reason)
            raise
        cards = await _read_vacancy_cards(page, base_url)
        pages_read += 1
        page_ids = [card["id"] for card in cards]
        for card in cards:
            vid = card["id"]
            if vid not in collected_ids:
                collected_ids.add(vid)
                out.append(card)
                if is_seen is not None and is_seen(vid):
                    known_ids.add(vid)
        reason = page_stop_reason(pages_read, page_ids, known_ids, max_pages=max_pages,
                                  stop_seen_share=stop_seen_share)
        if reason is not None:
            break
        await sleep(random.uniform(*page_delay))
    if stats is not None:
        stats.update(pages=pages_read, cards=len(out), new=len(out) - len(known_ids), stop=reason)
    logging.getLogger("jobbot").info(
        "[part_hh] выдача: страниц %d, карточек %d, новых %d, стоп: %s",
        pages_read, len(out), len(out) - len(known_ids), reason,
    )
    return out


class _VacancyText(str):
    def __new__(cls, value, description_found):
        result = super().__new__(cls, value)
        result.description_found = description_found
        return result


async def fetch_vacancy_text(page, url: str) -> str:
    """Открыть страницу вакансии и вернуть текст описания."""
    await _goto_guarded(page, url, wait_ms=1800,
                        block_msg='HH показал капчу на странице вакансии — остановка')
    desc = page.locator(SEL_DESCRIPTION)
    if await desc.count():
        return _VacancyText((await desc.first.inner_text()).strip(), True)
    # запасной вариант — весь основной текст
    try:
        return _VacancyText((await page.locator("main, body").first.inner_text()).strip()[:6000], False)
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

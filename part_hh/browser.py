"""Playwright-браузер для HH: персистентный контекст (куки/логин сохраняются).

Логинишься в HH один раз руками (part_hh/login.py), сессия ложится в
.hh_profile, дальше бот переиспользует её без пароля в коде.

Анти-бот (режим Б): реальный User-Agent, локаль/таймзона, маскировка
navigator.webdriver, человеческий slow_mo. Никакого параллелизма.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from playwright.async_api import BrowserContext, Playwright, async_playwright

from core.config import PROJECT_ROOT

_log = logging.getLogger("jobbot")

HH_PROFILE_DIR = PROJECT_ROOT / "part_hh" / ".hh_profile"

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")

_STEALTH = "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"


async def launch_hh(headless: bool = True, slow_mo: int = 0, cfg=None, *,
                    user_data_dir: Path | str | None = None
                    ) -> tuple[Playwright, BrowserContext]:
    """Запустить персистентный контекст HH. headless=False — видимое окно (для логина)."""
    profile_dir = Path(user_data_dir) if user_data_dir is not None else HH_PROFILE_DIR
    profile_dir.mkdir(parents=True, exist_ok=True)
    pw = await async_playwright().start()
    # channel="chrome" — используем установленный системный Google Chrome
    # (надёжнее bundled-сборки и лучше для анти-бота: настоящий Chrome).
    overrides = {}
    if cfg and cfg.browser_locale:
        overrides['locale'] = cfg.browser_locale
    if cfg and cfg.browser_timezone:
        overrides['timezone_id'] = cfg.browser_timezone
    ctx = await pw.chromium.launch_persistent_context(
        user_data_dir=str(profile_dir),
        channel="chrome",
        headless=headless,
        slow_mo=slow_mo,
        viewport={"width": 1366, "height": 768},
        user_agent=_UA,
        **overrides,
        args=["--disable-blink-features=AutomationControlled", "--no-first-run"],
    )
    await ctx.add_init_script(_STEALTH)
    return pw, ctx


@asynccontextmanager
async def hh_page(headless: bool = True, cfg=None, *, user_data_dir: Path | str | None = None):
    """Открыть HH-страницу под персистентным контекстом и ГАРАНТИРОВАННО закрыть
    браузер на выходе (в т.ч. при исключении/early-return внутри `async with`).

    Использование:
        async with hh_page() as page:
            ... работа со страницей ...

    Единый жизненный цикл launch -> выбор страницы -> teardown (был продублирован
    в run_hh_cycle/apply_single/run_nanny — источник риска «забыл закрыть»)."""
    if user_data_dir is None:
        pw, bctx = await launch_hh(headless=headless, cfg=cfg)
    else:
        pw, bctx = await launch_hh(headless=headless, cfg=cfg, user_data_dir=user_data_dir)
    try:
        page = bctx.pages[0] if bctx.pages else await bctx.new_page()
        yield page
    finally:
        # Ошибки teardown не роняют вызывающий код, но логируем WARN (не молчим):
        # залипший headless-Chrome виден в логе, а не утекает тихо.
        try:
            await bctx.close()
        except Exception:
            _log.warning("[part_hh] не удалось закрыть контекст браузера", exc_info=True)
        try:
            await pw.stop()
        except Exception:
            _log.warning("[part_hh] не удалось остановить Playwright", exc_info=True)


async def is_logged_in(page) -> bool:
    """Залогинены ли мы на HH (есть профиль соискателя в меню)."""
    try:
        sel = ("[data-qa='mainmenu_applicantProfile'], "
               "a[href*='/applicant/resumes'], [data-qa='mainmenu-userName']")
        return await page.locator(sel).count() > 0
    except Exception:
        return False


async def is_logged_out(page) -> bool:
    """True только при ЯВНОМ признаке разлогина: нет меню соискателя И есть кнопка входа.
    Консервативно: на переходной/грузящейся странице (ни того, ни другого) НЕ срабатывает —
    чтобы транзиентная недогрузка не трактовалась как разлогин (класс B)."""
    try:
        if await is_logged_in(page):
            return False
        # Реальная кнопка входа HH: data-qa="login mainmenu_loginButton" (список токенов,
        # поэтому ~= по токену, а не точное =). Плюс фолбэки на страницу/ссылку логина.
        # ВАЖНО: требуем ВИДИМУЮ кнопку — count() учитывает скрытые варианты (мобильное меню
        # и т.п.), и скрытая кнопка при ещё не прогрузившемся меню дала бы ложный разлогин.
        login = page.locator("[data-qa~='mainmenu_loginButton'], [data-qa='account-login'], "
                             "a[href*='/account/login']")
        for i in range(await login.count()):
            try:
                if await login.nth(i).is_visible():
                    return True
            except Exception:
                continue
        return False
    except Exception:
        # fail-safe: при ошибке НЕ трактуем как разлогин (не ставим ложную паузу),
        # но не молча — WARN в лог (CLAUDE.md, класс B).
        _log.warning("[part_hh] проверка разлогина не удалась", exc_info=True)
        return False

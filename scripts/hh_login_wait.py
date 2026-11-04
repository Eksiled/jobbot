r"""Релогин HH без input(): открывает окно и САМ опрашивает признак входа.

Запуск (бот должен быть остановлен):
    .\.venv\Scripts\python.exe scripts\hh_login_wait.py

Откроется видимое окно HH на странице входа. Залогинься вручную (телефон/почта + код).
Как войдёшь — скрипт сам это заметит (опрос каждые 2с, до 4 минут), сохранит сессию
в part_hh/.hh_profile и закроет окно. Ничего нажимать в терминале не нужно.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import load_app
from part_hh.browser import HH_PROFILE_DIR, launch_hh

# Признаки ВХОДА (меню соискателя / ссылки на свои резюме-отклики).
_LOGGED_IN = (
    "[data-qa='mainmenu-userName'], [data-qa='mainmenu_applicantProfile'], "
    "[data-qa='mainmenu_myResumes'], a[href*='/applicant/resumes'], "
    "a[href*='/applicant/negotiations']"
)
# Признак logout — видимая кнопка «Войти».
_LOGIN_LINK = "[data-qa='account-login'], a[href*='/account/login']"

_TIMEOUT_S = 240
_POLL_S = 2


async def _state(page) -> str:
    try:
        if await page.locator(_LOGGED_IN).count() > 0:
            return "in"
        if await page.locator(_LOGIN_LINK).count() > 0:
            return "out"
    except Exception:
        pass
    return "unknown"


async def main() -> None:
    app = load_app()
    pw, ctx = await launch_hh(headless=False, slow_mo=50)
    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
    try:
        try:
            await page.goto(app.cfg.hh.base_url + "/account/login", timeout=60000)
        except Exception:
            await page.goto(app.cfg.hh.base_url)

        print("\nОткрылось окно HH. Залогинься вручную в браузере (телефон/почта + код).")
        print(f"Жду вход до {_TIMEOUT_S} сек, опрос каждые {_POLL_S} сек. Ничего не нажимай тут.\n")

        loop = asyncio.get_running_loop()
        deadline = loop.time() + _TIMEOUT_S
        last = None
        while loop.time() < deadline:
            st = await _state(page)
            if st != last:
                human = {"in": "вижу вход ✅", "out": "ещё не вошёл…",
                         "unknown": "страница грузится/переход…"}[st]
                print(f"[{int(deadline - loop.time())}с осталось] {human}")
                last = st
            if st == "in":
                await page.wait_for_timeout(1500)  # дать докрутить куки
                print("\nВход выполнен ✅ Сессия сохранена.")
                print(f"Профиль: {HH_PROFILE_DIR}")
                return
            await page.wait_for_timeout(_POLL_S * 1000)

        print("\nВремя вышло — вход не обнаружен. Если ты всё же вошёл, сессия могла "
              "сохраниться; перепроверим инспектором. Профиль:", HH_PROFILE_DIR)
    finally:
        try:
            await ctx.close()
        except Exception:
            pass
        try:
            await pw.stop()
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(main())

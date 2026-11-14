"""Одноразовый логин в HH через видимое окно браузера.

Запусти ОДИН РАЗ в терминале:
    python -m part_hh.login

Откроется окно Chromium на странице входа HH. Залогинься вручную
(телефон/почта + код/пароль). Как войдёшь — вернись в терминал и нажми Enter.
Сессия сохранится в part_hh/.hh_profile, дальше бот откликается без пароля.
"""
from __future__ import annotations

import asyncio

from core.config import load_app
from part_hh.browser import HH_PROFILE_DIR, is_logged_in, launch_hh


async def main() -> None:
    app = load_app()
    pw, ctx = await launch_hh(headless=False, slow_mo=50, cfg=app.cfg.hh)
    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
    try:
        await page.goto(app.cfg.hh.base_url + "/account/login", timeout=60000)
    except Exception:
        await page.goto(app.cfg.hh.base_url)

    print("\nОткрылось окно HH. Залогинься вручную в браузере.")
    print("Как увидишь своё имя/резюме (т.е. вошёл) — вернись сюда и нажми Enter.")
    try:
        input()
    except EOFError:
        pass

    ok = await is_logged_in(page)
    if ok:
        print("Похоже, вход выполнен ✅")
    else:
        print("Не вижу явных признаков входа — убедись, что залогинился "
              "(если да, всё равно могло сохраниться).")
    print(f"Профиль сохранён: {HH_PROFILE_DIR}")
    await ctx.close()
    await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())

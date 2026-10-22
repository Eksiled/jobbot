"""Одноразовая OAuth-авторизация HH для API-пути Части 2.

Предусловие: зарегистрируй СВОЁ приложение на https://dev.hh.ru/admin
(тип — «Я хочу написать приложение»), получи client_id / client_secret,
укажи Redirect URI (например https://localhost). Впиши их в .env:
    HH_CLIENT_ID=...
    HH_CLIENT_SECRET=...
    HH_REDIRECT_URI=https://localhost

Запуск:  python -m part_hh.hh_auth
Скрипт даст ссылку: открой в браузере, войди в свой аккаунт hh и разреши доступ.
Тебя перекинет на redirect_uri?code=XXXX (страница может не открыться — это ок,
скопируй весь URL из адресной строки). Вставь его сюда — токен сохранится в
data/hh_token.json, и дальше API работает без браузера.
"""
from __future__ import annotations

import sys

from core.config import HH_TOKEN_PATH, load_app
from core.hh_api import HHApi, HHApiError


def main() -> int:
    app = load_app()
    s = app.settings
    missing = [n for n, v in (("HH_CLIENT_ID", s.hh_client_id),
                              ("HH_CLIENT_SECRET", s.hh_client_secret)) if not v]
    if missing:
        print("Не заданы в .env:", ", ".join(missing))
        print("Зарегистрируй приложение на https://dev.hh.ru/admin и впиши креды.")
        return 1

    api = HHApi(client_id=s.hh_client_id, client_secret=s.hh_client_secret,
                redirect_uri=s.hh_redirect_uri, token_path=HH_TOKEN_PATH)

    print("1) Открой эту ссылку в браузере, войди в hh и разреши доступ:\n")
    print("   " + api.authorize_url() + "\n")
    print("2) После разрешения тебя перекинет на")
    print(f"   {s.hh_redirect_uri}?code=XXXX  (страница может не загрузиться — это ок)")
    raw = input("3) Вставь сюда весь этот URL (или только значение code): ").strip()
    if not raw:
        print("Пусто. Отмена.")
        return 1

    try:
        api.exchange_code(raw)
    except HHApiError as e:
        print("Не удалось обменять код на токен:", e)
        return 1

    print(f"\n✅ Токен сохранён: {HH_TOKEN_PATH}")

    # smoke-тест: кто мы + сколько резюме
    try:
        resumes = api.resumes_mine()
        items = resumes.get("items", [])
        print(f"Резюме в аккаунте: {len(items)}")
        for r in items:
            print(f"  - id={r.get('id')}  «{r.get('title')}»  статус={(r.get('status') or {}).get('name','')}")
    except HHApiError as e:
        print("Токен сохранён, но проверочный запрос не прошёл:", e)
        return 1
    print("\nГотово. API-путь HH авторизован.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Обновить справочник специализаций Хабра `config/habr_divisions.json` с career.habr.com/vacancies (один GET, без логина).

Запуск: `.venv\\Scripts\\python.exe scripts\\refresh_habr_divisions.py`. Пишет файл только если разбор удался.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from part_habr.divisions import CATALOG_PATH, parse_groups  # noqa: E402


def main() -> int:
    request = Request("https://career.habr.com/vacancies", headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "ru"})
    with urlopen(request, timeout=30) as response:
        html = response.read().decode("utf-8")
    catalog = parse_groups(html)
    CATALOG_PATH.write_text(json.dumps(catalog, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{len(catalog)} специализаций -> {CATALOG_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

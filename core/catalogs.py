"""Динамический каталог ролей HH и стран/регионов для меню /settings.

Дефолты регионов зашиты; пользователь расширяет пул через /addrole <слово>
— поиск по официальным справочникам api.hh.ru/professional_roles и /areas, выбор
кнопкой (без знания ID). Добавленные записи — в data/catalogs.json.
Фетч справочников — stdlib urllib (без новых зависимостей), кэш на процесс.
"""
from __future__ import annotations

import json
import logging
import re
import urllib.request

from core.config import PROJECT_ROOT

_log = logging.getLogger("jobbot")
CATALOG_PATH = PROJECT_ROOT / "data" / "catalogs.json"
_UA = {"User-Agent": "jobbot/1.0"}

DEFAULT_AREAS = {113: "Россия", 40: "Казахстан", 16: "Беларусь", 28: "Грузия",
                 9: "Азербайджан", 48: "Киргизия", 97: "Узбекистан", 5: "Украина",
                 1001: "Другие регионы"}

_roles_cache: dict[int, str] | None = None
_areas_cache: dict[int, str] | None = None


# ---------------- хранение добавленных ----------------
def _load_added() -> dict:
    if not CATALOG_PATH.exists():
        return {"roles": {}, "areas": {}}
    try:
        d = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        return {"roles": d.get("roles", {}), "areas": d.get("areas", {})}
    except Exception:
        _log.exception("[catalogs] не удалось прочитать %s", CATALOG_PATH)
        return {"roles": {}, "areas": {}}


def _save_added(d: dict) -> None:
    CATALOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CATALOG_PATH.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")


def added_roles() -> dict[int, str]:
    return {int(k): v for k, v in _load_added()["roles"].items()}


def areas() -> dict[int, str]:
    added = {int(k): v for k, v in _load_added()["areas"].items()}
    return {**DEFAULT_AREAS, **added}


def add_role(rid: int, name: str) -> None:
    d = _load_added(); d["roles"][str(rid)] = name; _save_added(d)


def add_area(aid: int, name: str) -> None:
    d = _load_added(); d["areas"][str(aid)] = name; _save_added(d)


# ---------------- поиск по справочникам HH ----------------
def _fetch_json(url: str):
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def all_hh_roles() -> dict[int, str]:
    global _roles_cache
    if _roles_cache is None:
        data = _fetch_json("https://api.hh.ru/professional_roles")
        out: dict[int, str] = {}
        for cat in data.get("categories", []):
            for role in cat.get("roles", []):
                out[int(role["id"])] = role["name"]
        if not out:
            return out
        _roles_cache = out
    return _roles_cache


def all_hh_areas() -> dict[int, str]:
    global _areas_cache
    if _areas_cache is None:
        data = _fetch_json("https://api.hh.ru/areas")
        out: dict[int, str] = {}

        def walk(nodes):
            for n in nodes:
                out[int(n["id"])] = n["name"]
                walk(n.get("areas", []))

        walk(data)
        _areas_cache = out
    return _areas_cache


def search_roles(query: str, limit: int = 8) -> dict[int, str]:
    q = query.lower().strip()
    hits = {i: n for i, n in all_hh_roles().items() if q in n.lower()}
    return dict(list(hits.items())[:limit])


_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
NEAREST_MIN_PREFIX = 5   # общая основа слова не короче 5 букв: «тестирование» ~ «тестировщик», но не «тест» ~ «тестовый»


def _common_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        n += 1
    return n


def nearest_roles(query: str, roles: dict[int, str], limit: int = 8) -> dict[int, str]:
    """Ближайшие роли справочника, когда прямого вхождения нет: совпадает ОСНОВА слова (общий префикс слов
    ≥ NEAREST_MIN_PREFIX букв), а не произвольная подстрока. Порядок — по длине общей основы, затем как в справочнике."""
    words = [w for w in _WORD_RE.findall(query.lower()) if len(w) >= NEAREST_MIN_PREFIX]
    if not words:
        return {}
    scored: list[tuple[int, int, int, str]] = []
    for pos, (rid, name) in enumerate(roles.items()):
        best = max((_common_prefix(w, rw) for w in words for rw in _WORD_RE.findall(name.lower())), default=0)
        if best >= NEAREST_MIN_PREFIX:
            scored.append((-best, pos, rid, name))
    scored.sort()
    return {rid: name for _, _, rid, name in scored[:limit]}


def search_roles_nearest(query: str, limit: int = 8) -> dict[int, str]:
    return nearest_roles(query, all_hh_roles(), limit)


def search_areas(query: str, limit: int = 8) -> dict[int, str]:
    q = query.lower().strip()
    hits = {i: n for i, n in all_hh_areas().items() if q in n.lower()}
    return dict(list(hits.items())[:limit])

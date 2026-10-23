"""Динамический каталог ролей HH и стран/регионов для меню /settings.

Дефолты зашиты; пользователь расширяет пул через /addrole <слово> и /addarea <слово>
— поиск по официальным справочникам api.hh.ru/professional_roles и /areas, выбор
кнопкой (без знания ID). Добавленные записи — в data/catalogs.json, мёржатся поверх
дефолтов. Фетч справочников — stdlib urllib (без новых зависимостей), кэш на процесс.
"""
from __future__ import annotations

import json
import logging
import urllib.request
from pathlib import Path

from core.config import PROJECT_ROOT

_log = logging.getLogger("jobbot")
CATALOG_PATH = PROJECT_ROOT / "data" / "catalogs.json"
_UA = {"User-Agent": "jobbot/1.0 (eksiled1223@gmail.com)"}

DEFAULT_ROLES = {118: "Рекрутер / подбор", 69: "Менеджер по персоналу",
                 171: "Рук. отдела персонала", 38: "Директор по персоналу (HRD)",
                 117: "Специалист по кадрам", 153: "Менеджер по C&B"}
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


def roles() -> dict[int, str]:
    added = {int(k): v for k, v in _load_added()["roles"].items()}
    return {**DEFAULT_ROLES, **added}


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


def search_areas(query: str, limit: int = 8) -> dict[int, str]:
    q = query.lower().strip()
    hits = {i: n for i, n in all_hh_areas().items() if q in n.lower()}
    return dict(list(hits.items())[:limit])

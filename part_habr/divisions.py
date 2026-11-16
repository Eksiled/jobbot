"""Подбор специализаций Хабра (`habr.divisions`) по ролям профиля (#186, 1б).

Справочник специализаций — снимок страницы career.habr.com/vacancies в репо (`config/habr_divisions.json`, обновление —
`scripts/refresh_habr_divisions.py`). Подбор — LLM по образцу `core.onboard.select_hh_roles`; ничего не подобрали
(нет справочника / нет ролей / сбой модели / нераспознанный ответ) → `[]` и вакансии не режутся по специализации (класс B:
сбой ≠ вердикт, в кэш не пишется, следующий проход попробует снова). Явно заданные `habr.divisions` не трогаются.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from pathlib import Path

_LOG = logging.getLogger(__name__)
CATALOG_PATH = Path(__file__).resolve().parent.parent / "config" / "habr_divisions.json"
CACHE_PREFIX = "habr_divs:"
MAX_ROLES = 12


# ---------- справочник ----------

def parse_groups(html: str) -> list[dict]:
    """Справочник из HTML страницы вакансий: `"groups":[{id,title,children:[{id,title,hidden}]}]` → плоский список
    `{id, group, title}` без скрытых. Нет блока / битый JSON → `ValueError`."""
    start = html.find('"groups":[')
    if start < 0:
        raise ValueError("no groups block")
    pos = start + len('"groups":')
    depth, end = 0, -1
    in_str = esc = False
    for i in range(pos, len(html)):
        ch = html[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end < 0:
        raise ValueError("unterminated groups block")
    groups = json.loads(html[pos:end + 1])
    out = []
    for group in groups:
        for child in group.get("children") or []:
            if child.get("hidden") or not child.get("title"):
                continue
            out.append({"id": int(child["id"]), "group": str(group.get("title", "")), "title": str(child["title"])})
    if not out:
        raise ValueError("empty catalog")
    return out


def load_catalog(path: Path = CATALOG_PATH) -> list[dict] | None:
    """Справочник из файла репо; нет/битый → None (подбор «недоступен», не вердикт)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return [{"id": int(x["id"]), "group": str(x.get("group", "")), "title": str(x["title"])} for x in data] or None
    except (OSError, ValueError, TypeError, KeyError):
        _LOG.warning("Habr divisions catalog is unavailable: %s", path, exc_info=True)
        return None


# ---------- подбор ----------

def parse_selection(raw, by_id: dict[int, str]) -> list[str] | None:
    """Ответ модели (JSON-массив id из справочника) → названия специализаций. Нераспознанное → None (не «пусто»)."""
    if not isinstance(raw, str):
        return None
    text = re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    try:
        selected = json.loads(text)
    except ValueError:
        return None
    if not isinstance(selected, list):
        return None
    result: list[str] = []
    for value in selected:
        if isinstance(value, bool) or not (isinstance(value, int) or isinstance(value, str) and re.fullmatch(r"[0-9]+", value)):
            return None
        rid = int(value)
        if rid not in by_id:
            return None   # выдуманный id — весь ответ нераспознан
        if by_id[rid] not in result:
            result.append(by_id[rid])
    return result


def select_divisions(target_roles: list[str], textgen, catalog: list[dict] | None) -> list[str] | None:
    """Названия специализаций под роли профиля. `[]` — модель ответила «ничего не подходит»; None — подобрать не удалось."""
    roles = [r.strip()[:80] for r in target_roles if isinstance(r, str) and r.strip()][:MAX_ROLES]
    if not catalog or not roles or textgen is None:
        return None
    by_id = {item["id"]: item["title"] for item in catalog}
    listing = "\n".join(f"{item['id']}: {item['group']} / {item['title']}" for item in catalog)
    prompt = ("Select ALL Habr Career specializations matching the candidate's target positions. "
              "Synonyms are valid (Recruiter corresponds to a recruiting/talent-acquisition specialization). "
              "Do not select unrelated specializations merely for generic words like manager or lead. "
              "Return only a JSON array of IDs from the catalog; return [] if none match.\n"
              f"Target roles: {json.dumps(roles, ensure_ascii=False)}\nCatalog:\n{listing}")
    try:
        raw = textgen._call(textgen.relevance_model, prompt, max_tokens=500, effort="low", temperature=0)
    except Exception:
        _LOG.warning("Habr division selection call failed", exc_info=True)
        return None
    selected = parse_selection(raw, by_id)
    if selected is None:
        _LOG.warning("Habr division selection: unrecognised model answer")
    return selected


def profile_roles(ctx) -> list[str]:
    """Целевые роли всех профилей установки (без повторов, порядок сохранён)."""
    profiles = getattr(ctx.app, "profiles", None) or {"default": getattr(ctx.app, "profile", None)}
    seen: list[str] = []
    for profile in profiles.values():
        for role in getattr(profile, "target_roles", None) or []:
            if isinstance(role, str) and role.strip() and role.strip() not in seen:
                seen.append(role.strip())
    return seen


def _cache_key(roles: list[str]) -> str:
    return CACHE_PREFIX + hashlib.sha1("\n".join(sorted(r.casefold() for r in roles)).encode("utf-8")).hexdigest()[:16]


def cached_divisions(ctx) -> list[str]:
    """Ранее подобранные специализации для текущих ролей (из kv), без вызова модели. Нет/сбой чтения → []."""
    roles = profile_roles(ctx)
    if not roles:
        return []
    try:
        raw = ctx.db.get_meta(_cache_key(roles))
        data = json.loads(raw) if raw else []
        return [x for x in data if isinstance(x, str)] if isinstance(data, list) else []
    except Exception:
        _LOG.warning("Could not read the cached Habr divisions", exc_info=True)
        return []


async def effective_divisions(ctx) -> list[str]:
    """Специализации для прохода: заданные вручную `habr.divisions` как есть; иначе подобранные по ролям профилей
    (кэш в kv по хэшу ролей; в кэш — только ответ модели, сбой не кэшируется). Не вышло → `[]` (без фильтра)."""
    manual = list(ctx.app.cfg.habr.divisions)
    if manual:
        return manual
    roles = profile_roles(ctx)
    if not roles:
        return []
    cached = cached_divisions(ctx)
    if cached:
        return cached
    catalog = await asyncio.to_thread(load_catalog)
    selected = await asyncio.to_thread(select_divisions, roles, getattr(ctx, "textgen", None), catalog)
    if selected is None:
        ctx.log.warning("[habr] specializations were not selected by profile roles; no division filter this pass")
        return []
    if selected:
        try:
            ctx.db.set_meta(_cache_key(roles), json.dumps(selected, ensure_ascii=False))
        except Exception:
            ctx.log.warning("[habr] could not cache the selected specializations", exc_info=True)
    else:
        ctx.log.info("[habr] no catalog specialization matches the profile roles; no division filter")
    return selected

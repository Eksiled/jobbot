"""Подготовка предложений профиля и настроек по резюме."""
import argparse
import json
import logging
import re
from pathlib import Path
from urllib.request import urlopen

import yaml

from core.config import CONFIG_DIR, load_app
from core.cv_read import read_cv
from core.direction import MARKERS
from core.text_gen import build_textgen

ONBOARD_PROMPT = '''Ты помогаешь кандидату настроить ассистента поиска работы по его РЕЗЮМЕ.
Из текста CV извлеки структуру и верни СТРОГО один JSON-объект — без markdown, без пояснений.

ВАЖНО: различай ОПЫТ (что кандидат делал) и ЦЕЛЬ ПОИСКА (какие роли он хочет найти). Цель выводи из
желаемых ролей / позиционирования / заголовка и грейда, а НЕ из всего подряд опыта.

ТЕКСТ CV:
{cv_text}

Верни JSON со строго такими ключами (значения на языке CV, обычно русском; если чего-то в CV нет — пустая
строка или пустой список, НЕ выдумывай):
{{
 "name": "<имя>",
 "headline": "<позиционирование одной строкой>",
 "direction": "<one of: hr, engineering, data, product, design, marketing, sales, finance, support_ops>",
 "summary": "<2-3 предложения о кандидате>",
 "location": "<город; готовность к релокации/удалёнке если есть>",
 "work_format": "<remote, office или hybrid; если неизвестно — пусто>",
 "salary_expectation": "<вилка если указана в CV, иначе пусто>",
 "target_roles": ["<желаемые роли, 3-7>"],
 "target_sphere": "<1-3 предложения: ЦЕЛЕВАЯ сфера/направление ролей, которые искать>",
 "relevant_examples": ["<5-10 названий ролей, ПОДХОДЯЩИХ под цель>"],
 "reject_examples": ["<8-15 названий ролей, которые НЕ подходят: смежные-но-не-то и другие профессии>"],
 "seniority": "<целевой грейд + что считать слишком низким (стажёр/джун/массовое/низкая зп)>",
 "target_domains": ["<ЦЕЛЕВЫЕ отрасли/домены, если явно хочет; иначе из сильного релевантного опыта>"],
 "experience_domains": ["<отрасли ОПЫТА кандидата>"],
 "skills": ["<ключевые навыки/инструменты, 5-12>"],
 "filter_keywords": ["<слова-маркеры целевых ролей для keyword-гейта, РУС и АНГЛ, 8-20>"],
 "role_exclude": ["<слова для жёсткого отсева нецелевого, если явно; иначе пусто>"],
 "hh_role_names": ["<2-5 названий ролей для поиска на HH, строго ПО-РУССКИ как в справочнике hh.ru, напр. 'Руководитель проектов', 'Менеджер по персоналу', 'Специалист по подбору персонала'>"]
}}
Правила: target_* = ЦЕЛЬ (что искать); experience_domains/skills = ОПЫТ. В reject_examples включай смежные
роли, которые легко спутать, но кандидат их НЕ ищет.'''

_STRINGS = ("name", "headline", "summary", "location", "work_format", "salary_expectation",
            "target_sphere", "seniority")
_LISTS = ("target_roles", "relevant_examples", "reject_examples", "target_domains",
          "experience_domains", "skills", "filter_keywords", "role_exclude", "hh_role_names")


def extract_from_cv(cv_text: str, textgen) -> dict:
    prompt = ONBOARD_PROMPT.format(cv_text=cv_text)
    raw = textgen._call(textgen.relevance_model, prompt, max_tokens=2800,
                        effort="low", temperature=0.2)
    if not isinstance(raw, str):
        raise ValueError(f"Некорректный ответ LLM: {str(raw)[:200]}")
    text = raw.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("ожидался объект")
        for key in _STRINGS:
            if key in data and not isinstance(data[key], str):
                raise ValueError(f"поле {key} должно быть строкой")
        for key in _LISTS:
            if key in data and (not isinstance(data[key], list) or
                                not all(isinstance(item, str) for item in data[key])):
                raise ValueError(f"поле {key} должно быть списком строк")
        if "contacts" in data and (not isinstance(data["contacts"], dict) or
                                   not all(isinstance(k, str) and isinstance(v, str)
                                           for k, v in data["contacts"].items())):
            data.pop("contacts")
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Некорректный ответ LLM: {raw[:200]}") from exc
    return {**{key: data.get(key, "") for key in _STRINGS},
            "direction": data.get("direction") if isinstance(data.get("direction"), str) and data["direction"] in MARKERS else "",
            **{key: data.get(key, []) for key in _LISTS},
            **({"contacts": data["contacts"]} if "contacts" in data else {})}


def build_profile_yaml(data: dict, base_contacts: dict | None = None) -> dict:
    result = {key: data.get(key, "") for key in _STRINGS}
    direction = data.get('direction')
    result['direction'] = direction if isinstance(direction, str) and direction in MARKERS else ''
    result["work_format"] = result["work_format"] or "remote"
    if result["work_format"] in ("office", "hybrid") and not result["location"].strip():
        result["location"] = "TODO: укажите город или страну для HH"
    result.update({key: data.get(key, []) for key in
                   ("target_roles", "relevant_examples", "reject_examples", "target_domains", "skills")})
    result["domains"] = data.get("experience_domains", [])
    result["contacts"] = dict(data.get("contacts") or (base_contacts if isinstance(base_contacts, dict) else {}))
    return result


def build_config_suggestions(data: dict, hh_roles=None) -> dict:
    ids = []
    for item in hh_roles or []:
        if item.get("candidates"):
            try:
                ids.append(int(item["candidates"][0]["id"]))
            except (KeyError, TypeError, ValueError, OverflowError):
                logging.getLogger(__name__).warning("Invalid HH role candidate id", exc_info=True)
    ids = list(dict.fromkeys(ids))
    return {"resumes": [{"key": "default", "title": "Основное резюме",
                         "profile": "config/profile.local.yaml", "professional_role": ids}],
        "tg_monitor": {"filter": {
        "keywords": data.get("filter_keywords", []), "role_exclude": data.get("role_exclude", [])}},
        "hh": {"search": {"professional_role": [], "schedule": "remote"}}}


def resolve_hh_roles(names: list[str], catalog: dict | None = None) -> list[dict]:
    if not names:
        return []
    if catalog is None:
        try:
            with urlopen("https://api.hh.ru/professional_roles", timeout=15) as response:
                catalog = json.load(response)
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning("Не удалось загрузить каталог ролей HH: %s", exc)
            return []
    roles = [role for category in catalog.get("categories", [])
             for role in category.get("roles", []) if "id" in role and "name" in role]

    def score(query, role):
        # base: точное/подстрочное совпадение (только оно допускает кандидата);
        # overlap общих слов — лишь для сортировки, НЕ для включения (иначе общие
        # слова «руководитель/отдела/менеджер» тащат чужие роли).
        a, b = query.casefold().strip(), role["name"].casefold().strip()
        if not a or not b:
            return 0, 0
        base = 100 if a == b else 10 if (a in b or b in a) else 0
        overlap = len(set(re.findall(r"\w+", a)) & set(re.findall(r"\w+", b)))
        return base, overlap

    result = []
    for name in names:
        matches = sorted(((score(name, role), role) for role in roles),
                         key=lambda item: (-item[0][0], -item[0][1]))
        result.append({"query": name, "candidates": [
            {"id": role["id"], "name": role["name"]}
            for (base, _overlap), role in matches if base > 0][:3]})
    return result


def onboard(cv_path, out_dir=CONFIG_DIR, textgen=None) -> dict:
    cv_text = read_cv(cv_path)
    if textgen is None:
        app = load_app()
        textgen = build_textgen(app.cfg.models, app.settings)
    if textgen is None:
        raise RuntimeError("LLM недоступна: проверьте настройки и ключ провайдера")
    data = extract_from_cv(cv_text, textgen)
    profile = build_profile_yaml(data)
    hh_roles = resolve_hh_roles(data["hh_role_names"])
    config = build_config_suggestions(data, hh_roles)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = [out_dir / "profile.local.proposed.yaml", out_dir / "config.local.proposed.yaml"]
    for path, content in zip(paths, (profile, config), strict=False):
        with path.open("w", encoding="utf-8") as fh:
            yaml.safe_dump(content, fh, allow_unicode=True, sort_keys=False)
    return {"profile": profile, "config": config,
            "hh_roles": hh_roles, "proposed_paths": paths}


def main() -> None:
    parser = argparse.ArgumentParser(description="Подготовить профиль и настройки по CV")
    parser.add_argument("cv_path", help="Путь к резюме")
    args = parser.parse_args()
    result = onboard(args.cv_path, CONFIG_DIR)
    for path in result["proposed_paths"]:
        print(f"Записано: {path}")
    profile = result["profile"]
    print(f"Целевая сфера: {profile['target_sphere']}")
    print(f"Направление: {profile['direction'] or 'авто'}")
    print(f"Целевые роли: {', '.join(profile['target_roles'])}")
    print(f"Целевые домены: {', '.join(profile['target_domains'])}")
    for item in result["hh_roles"]:
        print(f"HH — {item['query']}:")
        for role in item["candidates"]:
            print(f"  {role['name']} (ID: {role['id']})")
    print("Проверь предложенные роли и .proposed.yaml, при согласии переименуй в "
          "config/profile.local.yaml / config/config.local.yaml.")
    if profile["location"].startswith("TODO:"):
        print("Укажи город или страну в location профиля для определения региона HH.")


if __name__ == "__main__":
    main()

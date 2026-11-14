"""Подготовка предложений профиля и настроек по резюме."""
import argparse
import json
import logging
import re
from pathlib import Path

import yaml

from core.catalogs import all_hh_roles
from core.config import CONFIG_DIR, load_app
from core.cv_read import read_cv
from core.direction import MARKERS, map_target_domains
from core.privacy import mask_all_contacts
from core.text_gen import build_textgen
from core.text_match import TG_SERVICE_PATHS, _kw_hit

_LOG = logging.getLogger(__name__)
_NUMBER = re.compile(r'\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?')
_FREELANCE = re.compile(r'\b(?:фриланс\w*|freelance\w*|самозанят\w*|self-employed|ип|индивидуальн\w+\s+предпринимател\w*|independent\s+contractor|contractor)\b', re.IGNORECASE)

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
 "metrics": ["<3-8 конкретных достижений с цифрами; каждое начинается с названия компании/проекта, где оно было, формат 'Компания: факт'>"],
 "experience": [{{"company": "...", "role": "...", "period": "...", "highlights": ["<2-4 факта именно этого места работы>"]}}],
 "filter_keywords": ["<слова-маркеры целевых ролей для keyword-гейта, РУС и АНГЛ, 8-20>"],
 "role_exclude": ["<слова для жёсткого отсева нецелевого, если явно; иначе пусто>"],
 "hh_role_names": ["<2-5 названий ролей для поиска на HH, строго ПО-РУССКИ как в справочнике hh.ru, напр. 'Руководитель проектов', 'Менеджер по персоналу', 'Специалист по подбору персонала'>"]
}}
Правила: target_* = ЦЕЛЬ (что искать); experience_domains/skills = ОПЫТ. В reject_examples включай смежные
роли, которые легко спутать, но кандидат их НЕ ищет.
Никогда не включай в reject_examples роли из опыта, заголовка или целевые роли.
filter_keywords: только названия целевых ролей/профессий и их основы (RU и EN), никогда отрасли/домены
(fintech, e-commerce, crypto) или общие слова (product, metrics, roadmap, discovery).
Факты бери ТОЛЬКО из текста CV, никогда не выдумывай числа, компании или результаты. Если в CV нет цифр, metrics = [].
Для фриланса и самозанятости указывай company точно как в CV, а если названия нет — «Фриланс».
Опыт перечисляй от последнего места работы к более ранним. Один факт = одно место работы: никогда не объединяй
достижения разных компаний в одном пункте и не переноси тип бизнеса или продукт одной компании на другую.'''

_STRINGS = ("name", "headline", "summary", "location", "work_format", "salary_expectation",
            "target_sphere", "seniority")
_LISTS = ("target_roles", "relevant_examples", "reject_examples", "target_domains",
          "experience_domains", "skills", "filter_keywords", "role_exclude", "hh_role_names")

_GENERIC_KEYWORDS = frozenset({
    'product', 'продукт', 'project', 'проект', 'manager', 'менеджер', 'metrics', 'метрики',
    'roadmap', 'discovery', 'analytics', 'аналитика', 'e-commerce', 'ecommerce', 'growth',
    'strategy', 'стратегия', 'management', 'управление',
    'маркетинг', 'marketing', 'дизайн', 'design', 'finance', 'финансы', 'финанс',
    'trading', 'торговля', 'sales', 'продажи', 'ux', 'ui', 'accounting', 'бухгалтерия',
    'data', 'данные', 'security', 'безопасность', 'support', 'поддержка', 'legal',
    'content', 'контент', 'education', 'образование', 'operations',
})
_HANDLE = r"[A-Za-z][A-Za-z0-9_]{4,31}"
_EMAIL = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}(?![\w-]|\.(?=[\w.-]))")
_TG_RESERVED = r"(?:" + '|'.join(map(re.escape, sorted(TG_SERVICE_PATHS))) + r")"
_TG_PATH = r"(?!" + _TG_RESERVED + r"(?!\w))(" + _HANDLE + r")(?![\w/])"
_TG_LINK = re.compile(r"(?<![\w.])(?:https?://)?t\.me/" + _TG_PATH, re.I)
_LABELED_TG = re.compile(
    r"\b(?:telegram|tg|телеграмм|телеграм|тг)\b\s*[:：\-–—]?\s*"
    r"(?:@|(?:https?://)?t\.me/)" + _TG_PATH, re.I)


def extract_contacts(cv_text: str) -> dict:
    """Extract unambiguous Telegram and first email contacts from CV text."""
    result = {}
    match = _LABELED_TG.search(cv_text) or _TG_LINK.search(cv_text)
    if match:
        result['telegram'] = '@' + match.group(1)
    email = _EMAIL.search(cv_text)
    if email:
        result['email'] = email.group()
    return result


def _clean_rejects(rejects: list[str], roles: list[str]) -> list[str]:
    def stem(word: str) -> str:
        if re.fullmatch(r'[a-z]+', word):
            suffixes = ('ements', 'ement', 'ments', 'ment', 'ers', 'er', 'ings', 'ing', 's')
        elif re.fullmatch(r'[а-яё]+', word):
            suffixes = ('ами', 'ями', 'ов', 'ев', 'ей', 'ом', 'ем', 'ах', 'ях',
                        'а', 'я', 'ы', 'и', 'у', 'ю', 'е', 'о')
        else:
            return word
        for suffix in suffixes:
            if word.endswith(suffix) and len(word) - len(suffix) >= 4:
                return word[:-len(suffix)]
        return word

    def stems(text: str) -> tuple[str, ...]:
        return tuple(stem(word) for word in re.findall(r'\w+', text.casefold()))

    def contained(shorter: tuple[str, ...], longer: tuple[str, ...]) -> bool:
        return len(shorter) >= 2 and any(
            longer[index:index + len(shorter)] == shorter for index in range(len(longer) - len(shorter) + 1)
        )

    result = []
    candidates = [stems(role) for role in roles]
    for item in rejects:
        normalized = stems(item)
        if normalized and any(role and (normalized == role or contained(normalized, role) or
                                       contained(role, normalized)) for role in candidates):
            _LOG.warning("Reject example overlaps candidate role; discarded: %r", item)
        else:
            result.append(item)
    return result


def _clean_keywords(data: dict) -> list[str]:
    excluded = {x.casefold().strip() for key in ('skills', 'target_domains', 'experience_domains')
                for x in data.get(key, [])}
    roles = {x.casefold().strip() for key in ('target_roles', 'relevant_examples') for x in data.get(key, [])}
    result = []
    for keyword in data.get('filter_keywords', []):
        kw = keyword.casefold().strip()
        role_marker = kw in roles or any(_kw_hit(kw, marker) for markers in MARKERS.values() for marker in markers)
        if not kw or (kw not in roles and (kw in _GENERIC_KEYWORDS or
                (not role_marker and (kw in excluded or map_target_domains([kw])[0])))):
            _LOG.warning("Non-role filter keyword discarded: %r", keyword)
        else:
            result.append(keyword)
    if not result:
        result = list(dict.fromkeys(x for key in ('target_roles', 'relevant_examples')
                                    for x in data.get(key, []) if x.strip()))
        if not result:
            _LOG.warning("No role keywords available after CV extraction")
    return result


def _numbers(text: str) -> set[str]:
    return {re.sub(r'[ \u00a0\u202f]', '', number).replace(',', '.')
            for number in _NUMBER.findall(text)}


def _clean_metrics(items, cv_text: str) -> list:
    if not isinstance(items, list):
        _LOG.warning("Invalid metrics in CV extraction; discarded")
        return []
    cv_numbers = _numbers(cv_text)
    result = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            _LOG.warning("Invalid metrics item in CV extraction; discarded: %r", str(item)[:200])
        elif not _numbers(item) <= cv_numbers:
            missing = _numbers(item) - cv_numbers
            _LOG.warning("Unsupported number(s) %s in metrics item; discarded: %r",
                         sorted(missing), item[:200])
        else:
            result.append(item)
    return result


def _clean_experience(items, cv_text: str) -> list:
    if not isinstance(items, list):
        _LOG.warning("Invalid experience in CV extraction; discarded")
        return []
    cv_numbers = _numbers(cv_text)
    result = []
    for item in items:
        if not isinstance(item, dict):
            _LOG.warning("Invalid experience item in CV extraction; discarded: %r", str(item)[:200])
            continue
        entry = {key: item.get(key, "") for key in ("company", "role", "period")}
        entry["highlights"] = item.get("highlights", [])
        if (not all(isinstance(entry[key], str) for key in ("company", "role", "period"))
                or not isinstance(entry["highlights"], list)
                or not all(isinstance(fact, str) for fact in entry["highlights"])):
            _LOG.warning("Invalid experience item in CV extraction; discarded: %r", str(item)[:200])
            continue
        if not entry["company"].strip():
            if _FREELANCE.search(cv_text) and any(_FREELANCE.search(value) for value in
                   [entry["role"], entry["period"], *entry["highlights"]]):
                entry["company"] = "Фриланс"
            else:
                _LOG.warning("Invalid experience item in CV extraction; discarded: %r", str(item)[:200])
                continue
        highlights = []
        for fact in entry["highlights"]:
            if not _numbers(fact) <= cv_numbers:
                missing = _numbers(fact) - cv_numbers
                _LOG.warning("Unsupported number(s) %s in experience highlight for company %r; discarded: %r",
                             sorted(missing), entry["company"][:200], fact[:200])
            else:
                highlights.append(fact)
        entry["highlights"] = highlights
        result.append(entry)
    return result


def extract_from_cv(cv_text: str, textgen) -> dict:
    masked_cv, contacts = mask_all_contacts(cv_text)
    prompt = ONBOARD_PROMPT.format(cv_text=masked_cv)
    raw = textgen._call(textgen.relevance_model, prompt, max_tokens=4000,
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
            _LOG.warning("Invalid contacts in CV extraction; discarded")
            data.pop("contacts")
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Некорректный ответ LLM: {raw[:200]}") from exc
    experience = _clean_experience(data.get("experience", []), cv_text)
    roles = [data.get('headline', ''), *(entry['role'] for entry in experience),
             *data.get('target_roles', []), *data.get('relevant_examples', [])]
    return {**{key: data.get(key, "") for key in _STRINGS},
            "direction": (data.get("direction") if isinstance(data.get("direction"), str)
                          and data["direction"] in MARKERS else ""),
            **{key: data.get(key, []) for key in _LISTS},
            "metrics": _clean_metrics(data.get("metrics", []), cv_text),
            "experience": experience,
            "reject_examples": _clean_rejects(data.get('reject_examples', []), roles),
            "filter_keywords": _clean_keywords(data),
            "contacts": contacts}


def build_profile_yaml(data: dict, base_contacts: dict | None = None) -> dict:
    result = {key: data.get(key, "") for key in _STRINGS}
    direction = data.get('direction')
    result['direction'] = direction if isinstance(direction, str) and direction in MARKERS else ''
    if result["work_format"] in ("office", "hybrid") and not result["location"].strip():
        result["location"] = "TODO: укажите город или страну для HH"
    result.update({key: data.get(key, []) for key in
                   ("target_roles", "relevant_examples", "reject_examples", "target_domains", "skills",
                    "metrics", "experience", "filter_keywords", "role_exclude")})
    result["domains"] = data.get("experience_domains", [])
    result["contacts"] = dict(data.get("contacts") or (base_contacts if isinstance(base_contacts, dict) else {}))
    return result


def build_config_suggestions(data: dict, hh_roles=None) -> dict:
    ids = []
    for item in hh_roles or []:
        try:
            ids.append(int(item["id"]))
        except (KeyError, TypeError, ValueError, OverflowError):
            logging.getLogger(__name__).warning("Invalid HH role candidate id", exc_info=True)
    ids = list(dict.fromkeys(ids))
    return {"resumes": [{"key": "default", "title": "Основное резюме",
                         "profile": "config/profile.local.yaml", "professional_role": ids}],
        # Ключи keyword-гейта живут только в профиле (build_profile_yaml: filter_keywords/
        # role_exclude); глобальный tg_monitor.filter.keywords устарел и не пишется.
        "tg_monitor": {"channels": []},
        "hh": {"search": {"professional_role": []}}}


def _hh_catalog(catalog):
    if catalog is None:
        try:
            roles = all_hh_roles()
            if not roles:
                raise ValueError("empty catalog")
            return [{"id": rid, "name": name} for rid, name in roles.items()]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logging.getLogger(__name__).warning("Не удалось загрузить каталог ролей HH: %s", exc)
            return None
    try:
        roles = [role for category in catalog["categories"]
                 for role in category["roles"] if "id" in role and "name" in role]
        if not roles:
            raise ValueError("empty catalog")
        return roles
    except (KeyError, TypeError, ValueError) as exc:
        _LOG.warning("Invalid HH role catalog: %s", exc)
        return None


def resolve_hh_roles(names: list[str], catalog: dict | None = None) -> list[dict]:
    if not names:
        return []
    roles = _hh_catalog(catalog)
    if roles is None:
        return []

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
        candidates = []
        seen_ids = set()
        for (base, _overlap), role in matches:
            if base > 0 and role["id"] not in seen_ids:
                seen_ids.add(role["id"])
                candidates.append({"id": role["id"], "name": role["name"]})
        result.append({"query": name, "candidates": candidates})
    return result


_HH_GENERIC_WORDS = frozenset(["менеджер", "руководитель", "специалист", "директор", "начальник", "помощник", "ассистент", "заместитель", "главный", "ведущий", "старший", "младший", "отдел", "отдела", "по", "и", "manager", "head", "lead", "senior", "junior", "specialist", "director", "of", "the", "team"])


def _fallback_hh_role_matches(query: str, role_name: str) -> bool:
    def normalize(value):
        return " ".join(re.sub(r"[^\w\s]", " ", value.casefold()).split())

    query, role_name = normalize(query), normalize(role_name)
    if not query or not role_name:
        return False
    def contains(phrase, text):
        words = phrase.split()
        return any(word not in _HH_GENERIC_WORDS for word in words) and (
            f" {phrase} " in f" {text} ")
    return contains(query, role_name) or contains(role_name, query)


def select_hh_roles(target_roles: list[str], hh_role_names: list[str], textgen,
                    catalog: dict | None = None) -> dict:
    roles = _hh_catalog(catalog)
    if roles is None:
        return {"roles": [], "source": "unavailable"}
    try:
        by_id = {int(role["id"]): role["name"] for role in roles}
    except (TypeError, ValueError, OverflowError) as exc:
        _LOG.warning("Invalid HH role catalog: %s", exc)
        return {"roles": [], "source": "unavailable"}
    targets = [item[:80] for item in target_roles[:10]]
    hints = [item[:80] for item in hh_role_names[:10]]
    listing = "\n".join(f"{rid}: {name}" for rid, name in by_id.items())
    prompt = ("Select ALL HH catalog roles matching the candidate's target positions. "
                  "Synonyms are valid (QA Engineer corresponds to Тестировщик). "
                  "Do not select unrelated roles merely for generic words like менеджер or руководитель. "
                  "Return only a JSON array of IDs from the catalog; return [] if none match.\n"
                  f"Target roles: {json.dumps(targets, ensure_ascii=False)}\n"
                  f"Hints: {json.dumps(hints, ensure_ascii=False)}\nCatalog:\n{listing}")
    try:
        raw = textgen._call(textgen.relevance_model, prompt, max_tokens=500,
                            effort="low", temperature=0)
    except Exception:
        _LOG.warning("HH role selection call failed; using conservative fallback", exc_info=True)
    else:
        try:
            if not isinstance(raw, str):
                raise ValueError("non-string response")
            text = re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.IGNORECASE)
            text = re.sub(r"\s*```$", "", text)
            selected = json.loads(text)
            if not isinstance(selected, list) or any(
                isinstance(value, bool) or not (isinstance(value, int) or
                isinstance(value, str) and re.fullmatch(r"[0-9]+", value)) for value in selected
            ):
                raise ValueError("expected a list of integer IDs")
            if not selected:
                _LOG.info("HH role selection returned no matches")
            result = []
            seen = set()
            for value in selected:
                rid = int(value)
                if rid not in by_id:
                    raise ValueError(f"unknown ID: {rid}")
                if rid not in seen:
                    seen.add(rid)
                    result.append({"id": rid, "name": by_id[rid]})
            return {"roles": result, "source": "llm"}
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            _LOG.warning("HH role selection failed; using conservative fallback: %s", exc)
    queries = targets + hints
    return {"roles": [{"id": rid, "name": name} for rid, name in by_id.items()
                      if any(_fallback_hh_role_matches(query, name) for query in queries)],
            "source": "fallback"}


def onboard(cv_path, out_dir=CONFIG_DIR, textgen=None) -> dict:
    cv_text = read_cv(cv_path)
    if textgen is None:
        app = load_app()
        textgen = build_textgen(app.cfg.models, app.settings, profiles=[app.profile, *app.profiles.values()])
    if textgen is None:
        raise RuntimeError("LLM недоступна: проверьте настройки и ключ провайдера")
    data = extract_from_cv(cv_text, textgen)
    profile = build_profile_yaml(data)
    selection = select_hh_roles(data["target_roles"], data["hh_role_names"], textgen)
    hh_roles = selection["roles"]
    config = build_config_suggestions(data, hh_roles)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = [out_dir / "profile.local.proposed.yaml", out_dir / "config.local.proposed.yaml"]
    for path, content in zip(paths, (profile, config), strict=False):
        with path.open("w", encoding="utf-8") as fh:
            yaml.safe_dump(content, fh, allow_unicode=True, sort_keys=False)
    return {"profile": profile, "config": config,
            "hh_roles": hh_roles, "hh_roles_source": selection["source"],
            "hh_role_names": data["hh_role_names"], "proposed_paths": paths}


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
        print(f"HH — {item['name']} (ID: {item['id']})")
    print(f"Источник подбора ролей HH: {result['hh_roles_source']}")
    print("Проверь предложенные роли и .proposed.yaml, при согласии переименуй в "
          "config/profile.local.yaml / config/config.local.yaml.")
    if profile["location"].startswith("TODO:"):
        print("Укажи город или страну в location профиля для определения региона HH.")
    print("Каналы Telegram не наследуются от чужого конфига: после запуска бота подбери их командой /channels "
          "(выборка из каталога по направлению профиля).")


if __name__ == "__main__":
    main()

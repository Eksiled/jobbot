"""Скоринг v2 «в тени» — чистая часть (без сети, LLM, БД и aiogram).

v2 считается рядом с v1 и ни на что не влияет: результат победителя кладётся в `match_scores`
под ключ `"v2"` его записи, на карточке — строка «🧪 v2: N%» и кнопка разбивки.
I/O (LLM-вызов, проверка на старте, обработчик кнопки) — в `core/scoring_v2_shadow_io.py`.

Инвариант (класс B): сбой или отсутствие данных — это `None`, а не 0.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from core.scoring import best_key_from_scores
from core.scoring_v2 import (
    COMPANY_MODELS,
    COMPANY_TIERS,
    DETAIL_LEVELS,
    WORK_FORMATS,
    ProfileCheck,
    V2Result,
    _enum,
    _text,
    validate_scoring_v2,
    validate_scoring_v2_split,
)
from core.scoring_v2 import (
    _is_num as _finite_num,
)

V2_KEY = "v2"
V2_CALLBACK_PREFIX = "v2b:"
V2_SOURCES = ("tg", "hh", "habr", "linkedin", "ats")
V2_BUTTON_TEXT = "🧪 разбивка v2"
NO_V2_TEXT = "Для этой вакансии нет оценки v2"
SEND_FAILED_TEXT = "Не удалось отправить разбивку v2"

CRITERION_LABELS: dict[str, str] = {
    "salary": "Зарплата",
    "role_grade": "Роль и грейд",
    "tasks": "Задачи",
    "format": "Формат работы",
    "domain": "Домен",
    "company_tier": "Тип компании",
    "company_model": "Модель компании",
    "employment": "Занятость",
    "currency": "Валюта оплаты",
    "stack": "Стек",
}
BONUS_LABELS: dict[str, str] = {"relocation": "релокация", "benefits": "бенефиты"}

_CALLBACK_RE = re.compile(r"v2b:(tg|hh|habr|linkedin|ats):([0-9]{1,20})")


def _is_num(value: Any) -> bool:
    return type(value) in (int, float)


def check_scoring_v2(cfg, profiles, default_profile) -> list[str]:
    """Ошибки конфигурации скоринга v2 (пусто = можно включать).

    `profiles` — `app.profiles`; пусто (single-режим) → проверяется `{"default": default_profile}`.
    Исключение проверки — тоже ошибка (v2 остаётся выключенным), наружу не летит.
    """
    mapping = profiles if isinstance(profiles, Mapping) and profiles else {"default": default_profile}
    try:
        return list(validate_scoring_v2(cfg, mapping))
    except Exception as exc:
        return [f"проверка конфигурации упала: {type(exc).__name__}: {exc}"]


def check_scoring_v2_split(cfg, profiles, default_profile) -> tuple[list[str], dict[str, ProfileCheck]]:
    """Return global and profile errors; failures are global errors."""
    mapping = profiles if isinstance(profiles, Mapping) and profiles else {"default": default_profile}
    try:
        return validate_scoring_v2_split(cfg, mapping)
    except Exception as exc:
        return [f"проверка конфигурации упала: {type(exc).__name__}: {exc}"], {}


def v2_entry(result: V2Result, preset_name: str | None, facts=None) -> dict | None:
    """Результат v2 → сериализуемая запись для `match_scores[<победитель>]["v2"]`; нет балла → None."""
    if result is None or type(result.score) is not int:
        return None
    clean = {}
    if isinstance(facts, dict):
        title = _text(facts.get("role_title"))
        clean = {
            "role_title": title[:200] if title else None,
            "company_tier": _enum(facts.get("company_tier"), COMPANY_TIERS),
            "company_model": _enum(facts.get("company_model"), COMPANY_MODELS),
            "detail_level": _enum(facts.get("detail_level"), DETAIL_LEVELS),
            "work_format": _enum(facts.get("work_format"), WORK_FORMATS),
            "salary_min": facts.get("salary_min") if _finite_num(facts.get("salary_min")) else None,
            "salary_max": facts.get("salary_max") if _finite_num(facts.get("salary_max")) else None,
            "salary_currency": _text(facts.get("salary_currency")),
        }
    return {
        "score": result.score,
        "work_format": clean.get("work_format"),
        "facts": clean,
        "raw": round(result.raw, 2) if _is_num(result.raw) else None,
        "cap": result.cap,
        "bonuses": {name: round(points, 2) for name, points in result.bonuses.items()},
        "salary_bonus": {"points": round(result.salary_bonus, 2), "note": result.salary_note},
        "breakdown": [
            {
                "name": item.name,
                "weight": round(item.weight, 4),
                "value": round(item.value, 4) if item.value is not None else None,
                "contribution": round(item.contribution, 2),
            }
            for item in result.breakdown
        ],
        "reason": result.reason,
        "warnings": list(result.warnings),
        "preset": preset_name,
    }


def attach_v2(scores: dict, best_key: str, entry: dict) -> dict:
    """Копия `scores` с `entry` под ключом `v2` у победителя; вход не мутируется.

    Нет записи победителя (или она не словарь) → возвращается исходный объект без изменений.
    """
    winner = scores.get(best_key) if isinstance(scores, dict) else None
    if not isinstance(winner, dict) or not isinstance(entry, dict):
        return scores
    result = dict(scores)
    result[best_key] = {**winner, V2_KEY: entry}
    return result


def v2_of(scores) -> dict | None:
    """Запись v2 профиля-победителя из разобранного `match_scores`; нет/битая → None."""
    key = best_key_from_scores(scores)
    if key is None:
        return None
    entry = scores[key].get(V2_KEY)
    if not isinstance(entry, dict) or type(entry.get("score")) is not int:
        return None
    return entry


def v2_warnings(entry) -> list[str]:
    """Return only string warnings from a saved v2 entry."""
    warnings = entry.get("warnings") if isinstance(entry, dict) else None
    return [item for item in warnings if isinstance(item, str)] if isinstance(warnings, list) else []


def v2_callback_data(src: str, ident) -> str | None:
    """`v2b:<src>:<id>` для кнопки разбивки; чужой источник / нечисловой id → None."""
    data = f"{V2_CALLBACK_PREFIX}{src}:{ident}"
    return data if _CALLBACK_RE.fullmatch(data) else None


def parse_v2_callback(data) -> tuple[str, str] | None:
    match = _CALLBACK_RE.fullmatch(data) if isinstance(data, str) else None
    return (match.group(1), match.group(2)) if match else None


def _pct(value: float) -> str:
    return f"{value * 100:.0f}%"


def _points(value: float) -> str:
    return f"{value:.1f}".rstrip("0").rstrip(".")


def format_breakdown(entry) -> str | None:
    """Текст сообщения-разбивки по сохранённой записи v2; запись битая/без балла → None."""
    if not isinstance(entry, dict) or type(entry.get("score")) is not int:
        return None
    head = f"🧪 Разбивка v2: {entry['score']}%"
    preset = entry.get("preset")
    if isinstance(preset, str) and preset:
        head += f" (пресет {preset})"
    lines = [head]
    lines.extend(v2_warnings(entry))
    lines.append("Пункт — вес × оценка:")
    breakdown = entry.get("breakdown")
    for item in breakdown if isinstance(breakdown, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            continue
        label = CRITERION_LABELS.get(item["name"], item["name"])
        weight = _pct(item["weight"]) if _is_num(item.get("weight")) else "?"
        value = item.get("value")
        if _is_num(value):
            lines.append(f"• {label} — {weight} × {_pct(value)}")
        else:
            lines.append(f"• {label} — {weight} (нет данных)")
    bonuses = entry.get("bonuses")
    parts = [
        f"{BONUS_LABELS.get(name, name)} +{_points(points)}"
        for name, points in (bonuses.items() if isinstance(bonuses, dict) else [])
        if isinstance(name, str) and _is_num(points)
    ]
    lines.append("Бонусы: " + (", ".join(parts) if parts else "нет"))
    salary = entry.get("salary_bonus")
    if isinstance(salary, dict) and _is_num(salary.get("points")):
        points = salary["points"]
        sign = "+" if points > 0 else "−" if points < 0 else ""
        line = f"Зарплата (бонус): {sign}{_points(abs(points))}"
        note = salary.get("note")
        if isinstance(note, str) and note:
            line += f" — {note}"
        lines.append(line)
    if _is_num(entry.get("raw")):
        lines.append(f"Балл до бонусов и потолка: {_points(entry['raw'])}")
    if _is_num(entry.get("cap")):
        lines.append(f"Потолок детальности: {_points(entry['cap'])}")
    reason = entry.get("reason")
    if isinstance(reason, str) and reason.strip():
        lines.append(f"Пометки: {' '.join(reason.split())}")
    text = "\n".join(lines)
    return text if len(text) <= 3500 else text[:3499] + "…"

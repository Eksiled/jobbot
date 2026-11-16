"""Сборка письма кодом (#185): приветствие по времени, завершение, контакт, формат/локация, порядок кусков.

Чистые правила без I/O: время приходит уже локальным (`now_local`, пояс — `general.timezone` — переводит вызывающий),
все тексты и пороги — из `LettersCfg`. Нейросеть пишет только `hook`/`why_me`/`answers`; всё остальное — код.
"""
from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from datetime import datetime
from functools import lru_cache

from core.config import LettersCfg
from core.letter_checks import gendered_forms
from core.letter_pieces import Language, Letter, Piece, PieceKind, Platform

# Порядок контактов вне Telegram: первый непустой.
CONTACT_KEYS = ("telegram", "email", "phone")
# Куски, которые вправе писать нейросеть, — в порядке письма (ответы и кодовые фразы идут первыми: решение владельца 16.11).
LLM_KINDS: tuple[PieceKind, ...] = ("answers", "hook", "why_me")


@lru_cache(maxsize=1)
def _default_cfg() -> LettersCfg:
    return LettersCfg()


def greeting(now_local: datetime, language: Language, cfg: LettersCfg) -> str:
    """RU: утро/день/вечер по часам `cfg.greeting.hours` (начало периода включительно; ночь до утра — вечер); EN — значение конфига."""
    if language != "ru":
        return cfg.greeting.en
    hours, words, hour = cfg.greeting.hours, cfg.greeting.ru, now_local.hour
    if hour >= hours["evening"] or hour < hours["morning"]:
        return words["evening"]
    return words["day"] if hour >= hours["day"] else words["morning"]


def pick_closing(platform: Platform, language: Language, key: str, cfg: LettersCfg, gender: str | None = None) -> str:
    """Завершение из набора площадки и языка; выбор стабилен по `key` (одна вакансия — одно завершение).
    Завершения с формой рода («Буду рад…», см. `gendered_forms`) берутся только при `gender == "male"`: при female,
    neutral и неизвестном роде такие фразы выпадают из набора (подставлять форму за пользователя нельзя).
    Нет подходящего набора — пустая строка (кусок пропустится при сборке)."""
    items = [c.strip() for c in cfg.closings.get(platform, {}).get(language, []) if c and c.strip()]
    if gender != "male" and language == "ru":
        items = [c for c in items if not gendered_forms(c)]
    if not items:
        return ""
    digest = hashlib.sha256((key or "").encode("utf-8")).digest()
    return items[int.from_bytes(digest[:8], "big") % len(items)]


def contact_line(platform: Platform, contacts: Mapping[str, str]) -> str | None:
    """Контакт для связи — только вне Telegram (в TG собеседник и так в диалоге). Нет контакта — `None`."""
    if platform == "tg":
        return None
    for key in CONTACT_KEYS:
        value = str((contacts or {}).get(key) or "").strip()
        if value:
            return value
    return None


def _as_list(value: object) -> list[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return []


def format_line(asks_format: bool, asks_location: bool, profile_scoring: Mapping,
                *, language: Language = "ru", cfg: LettersCfg | None = None) -> str | None:
    """Строка о формате работы/локации — только если вакансия об этом спрашивает. Зарплаты здесь нет (убрана из писем).
    Нет в профиле значения для того, о чём спросили, — не додумываем: `None` (или строка только про то, что есть)."""
    if not (asks_format or asks_location):
        return None
    cfg = cfg or _default_cfg()
    lang = "ru" if language == "ru" else "en"
    scoring = profile_scoring or {}
    names = cfg.format_names.get(lang, {})
    fmt = ""
    if asks_format:
        wanted = [v for v in _as_list(scoring.get("format_preference")) if v != "any"]
        fmt = ", ".join(names.get(v, v) for v in wanted)
    place = ""
    if asks_location:
        place = (_as_list(scoring.get("location_country")) or [""])[0]
    templates = cfg.format_templates.get(lang, {})
    if fmt and place and "both" in templates:
        return templates["both"].format(format=fmt, location=place)
    parts = []  # нет шаблона «both» — собираем из двух одиночных, ничего не теряем
    if fmt and "format" in templates:
        parts.append(templates["format"].format(format=fmt))
    if place and "location" in templates:
        parts.append(templates["location"].format(location=place))
    return " ".join(parts) or None


def assemble(*, platform: Platform, language: Language, llm_parts: Mapping[PieceKind, str], code_phrases: Sequence[str],
             now_local: datetime, closing_key: str, contacts: Mapping[str, str], asks_format: bool, asks_location: bool,
             profile_scoring: Mapping, cfg: LettersCfg, gender: str | None = None) -> Letter:
    """Письмо из кусков: приветствие · кодовые фразы · ответы · зацепка · почему подхожу · формат/локация · завершение · контакт.

    Из `llm_parts` берутся только `answers`/`hook`/`why_me` (приветствие, формат, завершение и контакт пишет код — даже
    если нейросеть их прислала). Пустые куски не создаются."""
    pieces: list[Piece] = []

    def add(kind: PieceKind, text: str | None, author: str) -> None:
        if text and text.strip():
            pieces.append(Piece(kind, text.strip(), author))  # type: ignore[arg-type]

    add("greeting", greeting(now_local, language, cfg), "code")
    for phrase in code_phrases:
        add("code_phrase", phrase, "code")
    for kind in LLM_KINDS:
        add(kind, llm_parts.get(kind), "llm")
    add("format", format_line(asks_format, asks_location, profile_scoring, language=language, cfg=cfg), "code")
    add("closing", pick_closing(platform, language, closing_key, cfg, gender), "code")
    add("contact", contact_line(platform, contacts), "code")
    return Letter(tuple(pieces), language, platform)

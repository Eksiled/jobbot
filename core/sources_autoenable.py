"""Автовключение источников после ПЕРВОЙ анкеты установки (#177) — чистые правила, без I/O.

Решение «что включать» — `plan_autoenable`; текст сообщения и кнопки «Выключить» — `build_message`.
Сеть (проба LinkedIn), запись в data/overrides.yaml и aiogram — снаружи (`part_onboard/sources_flow.py`).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

HH = "hh"
DISCOVERY = "disc"
LINKEDIN = "li"
HABR = "habr"
SOURCES = (HH, DISCOVERY, LINKEDIN, HABR)

# Ключи настроек (путь в конфиге = путь в data/overrides.yaml), которыми управляет источник.
SOURCE_KEYS: dict[str, tuple[tuple[str, ...], ...]] = {
    HH: (("hh", "screen_enabled"),),
    DISCOVERY: (("discovery", "enabled"), ("discovery", "auto_enabled")),
    LINKEDIN: (("linkedin", "enabled"),),
    HABR: (("habr", "enabled"),),
}
SOURCE_NAMES = {HH: "HH", DISCOVERY: "Поиск каналов", LINKEDIN: "LinkedIn", HABR: "Хабр Карьера"}
SOURCE_OFF_LABELS = {HH: "Выключить фон HH", DISCOVERY: "Выключить поиск каналов",
                     LINKEDIN: "Выключить LinkedIn", HABR: "Выключить Хабр"}
CB_OFF_PREFIX = "srcoff:"   # в меню настроек: callback_data = "set:srcoff:<источник>"

# Результат пробы гостевого поиска LinkedIn.
PROBE_OK = "ok"                    # ответ есть (в т.ч. 429 — временный лимит, не блокировка)
PROBE_UNREACHABLE = "unreachable"  # блокировка / нет соединения
PROBE_UNKNOWN = "unknown"          # непонятный ответ (5xx и т.п.) — ни да, ни нет


@dataclass(frozen=True)
class Decision:
    source: str
    enable: bool
    reason: str = ""   # код причины невключения: no_roles | no_starter | unreachable | unknown


def is_explicit(overrides: dict, source: str) -> bool:
    """Пользователь уже сам задал источник: любой из его ключей есть в overrides (даже `false`)."""
    for path in SOURCE_KEYS[source]:
        node = overrides
        for part in path:
            if not isinstance(node, dict) or part not in node:
                break
            node = node[part]
        else:
            return True
    return False


def plan_autoenable(*, has_hh_roles: bool, starter_ok: bool, linkedin_probe: str | None,
                    explicit: frozenset[str] = frozenset()) -> list[Decision]:
    """Решение по каждому источнику. Источники из `explicit` не трогаем (в результат не попадают).

    `linkedin_probe` — результат пробы или None, если проба не нужна/не делалась (тогда LinkedIn не трогаем).
    """
    out: list[Decision] = []
    if HH not in explicit:
        out.append(Decision(HH, True) if has_hh_roles else Decision(HH, False, "no_roles"))
    if DISCOVERY not in explicit:
        out.append(Decision(DISCOVERY, True) if starter_ok else Decision(DISCOVERY, False, "no_starter"))
    if LINKEDIN not in explicit and linkedin_probe is not None:
        if linkedin_probe == PROBE_OK:
            out.append(Decision(LINKEDIN, True))
        elif linkedin_probe == PROBE_UNREACHABLE:
            out.append(Decision(LINKEDIN, False, "unreachable"))
        else:
            out.append(Decision(LINKEDIN, False, "unknown"))
    if HABR not in explicit:   # открытый JSON, без логина и сети-пробы; роли HH и специализации не нужны (#186)
        out.append(Decision(HABR, True))
    return out


def should_enable_hh_on_role(overrides: dict, cfg) -> bool:
    """Первый /addrole: включить фон HH, если пользователь его не трогал (ключа нет в overrides) и он сейчас выключен."""
    return not is_explicit(overrides, HH) and not source_is_on(cfg, HH)


def set_cfg_path(cfg, path: tuple[str, ...], value) -> None:
    """Выставить значение в живом конфиге по пути ключей (как пишет тумблер меню)."""
    node = cfg
    for part in path[:-1]:
        node = getattr(node, part)
    setattr(node, path[-1], value)


def get_cfg_path(cfg, path: tuple[str, ...]):
    node = cfg
    for part in path:
        node = getattr(node, part)
    return node


def source_is_on(cfg, source: str) -> bool:
    return any(get_cfg_path(cfg, path) for path in SOURCE_KEYS[source])


def set_source(cfg, source: str, value: bool, write) -> bool:
    """Выставить все ключи источника в живом конфиге и записать их через `write(path_list, value)`.

    Единственное место записи ключей источника (автовключение и кнопка «Выключить»). Сбой записи → конфиг
    откатывается к прежним значениям, False.
    """
    before: dict[tuple[str, ...], object] = {}
    try:
        for path in SOURCE_KEYS[source]:
            before[path] = get_cfg_path(cfg, path)
            set_cfg_path(cfg, path, value)
            write(list(path), value)
    except Exception:
        logging.getLogger(__name__).warning("Could not save the %s source switch", source, exc_info=True)
        for path, old in before.items():
            set_cfg_path(cfg, path, old)
        return False
    return True


_ENABLED_TEXT = {
    HH: "✅ HH — фоновый поиск включён: ищу вакансии по твоим ролям и присылаю карточки сюда.",
    DISCOVERY: "✅ Поиск каналов включён: сам подбираю похожие каналы и добавляю подходящие.",
    LINKEDIN: "✅ LinkedIn включён: гостевой поиск у тебя открывается (входить в аккаунт не нужно).",
    HABR: ("✅ Хабр Карьера включён: удалённые вакансии оцениваю по твоему профилю (аккаунт не нужен, откликаешься сам). "
           "Специализации Хабра подберу по твоим ролям; не получится — смотрю все удалённые."),
}
_HABR_CUSTOM_TEXT = ("✅ Хабр Карьера включён: удалённые вакансии оцениваю по твоему профилю "
                     "(аккаунт не нужен, откликаешься сам). Специализации заданы тобой — ключ habr.divisions.")


def _disabled_text(decision: Decision, roles_hint: str) -> str:
    return {
        ("hh", "no_roles"): f"⏸ Фон HH выключен: добавь роли — /addrole ({roles_hint}) — после этого фон включится сам.",
        ("disc", "no_starter"): ("⏸ Поиск каналов выключен: стартовые каналы поставить не получилось. "
                                 "Добери их командой /channels, потом включи: /panel → Telegram → Поиск каналов."),
        ("li", "unreachable"): ("⏸ LinkedIn недоступен из вашей сети — нужен прокси. Если это был сбой сети, "
                                "включи позже: /panel → LinkedIn."),
        ("li", "unknown"): ("⏸ LinkedIn сейчас не ответил внятно, поэтому не включаю. "
                            "Попробуй позже: /panel → LinkedIn."),
    }.get((decision.source, decision.reason),
          f"⏸ {SOURCE_NAMES[decision.source]} выключен.")


def build_message(decisions: list[Decision], explicit: frozenset[str] = frozenset(),
                  failed: frozenset[str] = frozenset(), *, roles_hint: str, habr_custom_divisions: bool = False
                  ) -> tuple[str, list[tuple[str, str]]]:
    """Текст итогового сообщения и кнопки `(подпись, источник)` — по одной на каждый включённый источник.

    `failed` — источники, которые включить решили, но записать настройку не удалось. `habr_custom_divisions` —
    у пользователя заданы `habr.divisions` (подбор по ролям не обещаем).
    """
    lines = ["🔌 Что бот включил сам после анкеты:"]
    buttons: list[tuple[str, str]] = []
    for d in decisions:
        if d.enable and d.source in failed:
            lines.append(f"⚠️ {SOURCE_NAMES[d.source]}: не удалось сохранить настройку — "
                         "включи вручную: /panel.")
        elif d.enable:
            lines.append(_HABR_CUSTOM_TEXT if d.source == HABR and habr_custom_divisions else _ENABLED_TEXT[d.source])
            buttons.append((SOURCE_OFF_LABELS[d.source], d.source))
        else:
            lines.append(_disabled_text(d, roles_hint))
    for source in SOURCES:
        if source in explicit:
            lines.append(f"• {SOURCE_NAMES[source]}: ты уже настроил сам — не трогаю.")
    if buttons:
        lines.append("Не нужно — нажми «Выключить». Всё меняется и позже: /panel.")
    return "\n".join(lines), buttons

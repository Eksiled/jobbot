"""Pure state transitions of the onboarding questionnaire (#150).

The draft is a JSON-compatible dict kept in `kv` by `part_onboard.form_flow`. Every transition takes a
draft and an event and returns a new draft plus the messages to send; nothing here touches Telegram,
the database or the file system. LLM helpers are injected through an `assist` object whose methods
return `None` on failure (a failure is never a verdict on the user's answer).
"""

import copy
import re
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from core.config import LEGACY_PROFILE_KEYS
from core.cv_store import is_windows_reserved
from core.onboard_form import (
    ADJACENT_PCT_OPTIONS,
    BUTTON_CONFIRM,
    BUTTON_NONE,
    BUTTON_SKIP,
    FIELDS,
    FOLLOWUP_ADJACENT_PCT,
    FOLLOWUP_CONFIRM_AMOUNT,
    FOLLOWUP_CURRENCY,
    FOLLOWUP_LANGUAGE_LEVEL,
    FOLLOWUP_RELOCATION_COUNTRIES,
    FOLLOWUP_TRANSLATION,
    FORMAT_ANY,
    LANGUAGE_LEVELS,
    TEXT_TYPE_HINT,
    Field,
    FollowUp,
    Refs,
    Reject,
    active_fields,
    adjacent_with_pct,
    apply_answers,
    asks_text,
    can_finish,
    country_display,
    format_languages,
    is_filled,
    list_limit_reject,
    merge_roles,
    missing_fields,
    parse_answer,
    parse_list,
    prefill_text,
    question_fields,
    question_text,
    resolve_country,
    salary_with_currency,
    summary_lines,
    unfilled_required,
    unrecognised_domains,
    validate_keywords,
)
from core.onboard_gate import FORM_CALLBACK_PREFIX
from core.scoring_v2 import PLANK_CURRENCIES

VERSION = 1

PREFIX = FORM_CALLBACK_PREFIX
STEP_FIELD = "field"
STEP_SUMMARY = "summary"
STEP_FIX_PICK = "fix_pick"
STEPS = (STEP_FIELD, STEP_SUMMARY, STEP_FIX_PICK)
SUGGESTED_FIELDS = ("adjacent_roles", "filter_keywords")

CB_CONTINUE = PREFIX + "cont"
CB_CANCEL = PREFIX + "cancel"
CB_CANCEL_YES = PREFIX + "cy"
CB_BACK = PREFIX + "back"
CB_FINISH = PREFIX + "fin"
CB_FIX = PREFIX + "fix"
CB_FIX_BACK = PREFIX + "fpb"
CB_REROLES = PREFIX + "rr"
CB_NEW = PREFIX + "new"
CB_LATER = PREFIX + "later"
CB_REMIND_OFF = PREFIX + "roff"
CB_SHADOW = PREFIX + "shadow"

LABEL_CANCEL = "Отменить анкету"
LABEL_SKIP_FOR_NOW = "Пропустить пока"
LABEL_CONFIRM = "Всё верно"
LABEL_FIX = "Исправить поле"
LABEL_FINISH = "Да, дальше"
LABEL_REROLES = "🔁 Подобрать роли HH ещё раз"
LABEL_BACK_TO_SUMMARY = "Назад к профилю"
TEXT_BUTTONS_ONLY = "Выбери вариант кнопкой"
TEXT_STALE = "Эта кнопка устарела"
TEXT_CORRUPT = "Черновик анкеты повреждён — начни заново."
TEXT_NO_TRANSLATION = ("Перевод сделать не удалось — роли на втором языке можно добавить "
                       "через «Исправить поле» в конце анкеты.")
LABEL_KEEP_TITLES = "Это должность, оставить"
LABEL_TAKE_SUGGESTION = "Взять предложение"
LABEL_KEEP_CURRENT = "Оставить как есть"
LABEL_OTHER = "✏️ Другое — напишу"
TEXT_WRITE_OTHER = ("Напиши сферу текстом (можно несколько через запятую). Что есть в списке — отмечу сам; "
                    "чего нет — скажу прямо, и выбери кнопкой.")
ROLES_MISSING = "⚠️ Роли HH не подобраны: на HH профиль не ищется, пока не добавишь роли — /panel → ⚙️ Настройки → 👔 Роли"

_EXTRA_CODES = {BUTTON_CONFIRM: "c", BUTTON_NONE: "n", BUTTON_SKIP: "s"}
_SKIP_FOR_NOW = "p"
_WRITE_OTHER = "w"
_KEEP_TITLES = "a"
_TAKE_SUGGESTION = "t"
_KEEP_CURRENT = "k"
_FIELD_INDEX = {item.key: index for index, item in enumerate(FIELDS)}
_TRANSLATION_OPTIONS = ("Верно", "Без перевода")


@dataclass
class Msg:
    """One outgoing message: text and rows of (label, callback data) buttons."""
    text: str
    rows: list[list[tuple[str, str]]] = field(default_factory=list)


@dataclass
class Result:
    """Outcome of a transition."""
    draft: dict
    messages: list[Msg]
    stale: bool = False
    changed: bool = True
    edit: bool = False


def utcnow() -> str:
    return datetime.now(UTC).isoformat()


def roles_warning(source) -> str:
    return {"fallback": "⚠️ Нейросеть не ответила — роли подобраны запасным поиском, проверь",
            "unavailable": "⚠️ Справочник ролей HH недоступен — роли не подобраны"}.get(source, "")


def roles_line(roles) -> str:
    names = [str(role.get("name", "—")) for role in roles or [] if isinstance(role, Mapping)]
    return "Роли HH: " + ", ".join(names) if names else ROLES_MISSING


# --------------------------- draft structure ---------------------------

def new_draft(profile: dict, hh_roles: list, hh_roles_source: str, hh_role_names: list, cv_name: str) -> dict:
    return {
        "version": VERSION, "id": secrets.token_hex(4), "step": STEP_FIELD, "field": None, "followup": None,
        "return_to_summary": False, "answers": {}, "skipped": [], "attempts": {}, "hints": [], "hint_base": None,
        "title_override": None,
        "profile": copy.deepcopy(profile), "hh_roles": list(hh_roles), "hh_roles_source": hh_roles_source,
        "hh_role_names": list(hh_role_names), "suggested": {}, "cv_name": cv_name, "updated_at": utcnow(),
    }


def _str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(x, str) for x in value)


def _valid_suggestion(entry: Any) -> bool:
    return (isinstance(entry, dict) and _str_list(entry.get("items")) and _str_list(entry.get("basis"))
            and isinstance(entry.get("pending"), bool))


def _valid_hint_base(base: Any) -> bool:
    if base is None:
        return True
    return (isinstance(base, dict) and _str_list(base.get("items")) and type(base.get("index")) is int
            and 0 <= base["index"] < len(base["items"]))


def check_draft(draft: Any) -> dict | None:
    """Return the draft when its structure is usable, otherwise None.

    Optional keys: `hint_base` (list answer rejected because of one item: the hint button or a single typed
    item replaces just that item), `title_override` (roles the LLM called
    "not a job title", kept for the «Это должность, оставить» button), `applied` (key of the profile being
    written at finish).
    """
    if not isinstance(draft, dict) or draft.get("version") != VERSION:
        return None
    types = {"id": str, "answers": dict, "skipped": list, "attempts": dict, "hints": list, "profile": dict,
             "hh_roles": list, "hh_role_names": list, "suggested": dict, "cv_name": str,
             "return_to_summary": bool, "hh_roles_source": str}
    if any(not isinstance(draft.get(key), kind) for key, kind in types.items()):
        return None
    if draft.get("step") not in STEPS:
        return None
    if draft["step"] == STEP_FIELD and draft.get("field") not in _FIELD_INDEX:
        return None
    toggles = draft.get("toggles")
    if toggles is not None:
        if draft["step"] != STEP_FIELD or not _current_field(draft).multi or not _str_list(toggles):
            return None
        choices = [o.value for o in _current_field(draft).options() if o.value != FORMAT_ANY]
        if len(toggles) != len(set(toggles)) or any(value not in choices for value in toggles):
            return None
    followup = draft.get("followup")
    if followup is not None and (
            not isinstance(followup, dict) or draft["step"] != STEP_FIELD or _followup_code(followup) is None
            or all(spec.step != followup.get("step") for spec in _current_field(draft).followups)):
        return None
    if (any(not isinstance(item, str) for item in draft["hints"] + draft["skipped"])
            or any(type(value) is not int for value in draft["attempts"].values())
            or any(not _valid_suggestion(value) for value in draft["suggested"].values())
            or any(not isinstance(role, dict) for role in draft["hh_roles"])):
        return None
    override = draft.get("title_override")
    if (any(not _str_list(draft.get(key, [])) for key in
            ("kept_current", "original_target_roles", "hh_roles_basis"))
            or not _valid_hint_base(draft.get("hint_base"))
            or (override is not None and (not _str_list(override) or not override))
            or not isinstance(draft.get("applied", ""), str)
            or ("redo" in draft and (not isinstance(draft["redo"], str)
                                    or not re.fullmatch(r"[A-Za-z0-9_-]+", draft["redo"])) )):
        return None
    return draft


def effective_profile(draft: dict) -> dict:
    return apply_answers(draft["profile"], draft["answers"])


def summary_values(draft: dict) -> dict:
    """Answers plus CV values of fields that were never asked because `ask_if` was false."""
    values = dict(draft["answers"])
    for item in active_fields(effective_profile(draft)):
        if item.key not in values and item.ask_if is not None and not item.ask_if(draft["profile"]):
            values[item.key] = item.read(draft["profile"])
    return values


def finish_ready(draft: dict, refs: Refs) -> bool:
    return can_finish(summary_values(draft), effective_profile(draft), refs)


def missing_titles(draft: dict, refs: Refs) -> list[str]:
    keys = unfilled_required(summary_values(draft), effective_profile(draft), refs)
    return [item.title for item in FIELDS if item.key in keys]


def final_profile(draft: dict) -> dict:
    """The profile dict written at finish: CV draft + answers, legacy keys dropped."""
    return final_profile_over(draft["profile"], draft)


def final_profile_over(base: dict, draft: dict) -> dict:
    """Apply entered answers over a profile, retaining current values for kept fields."""
    kept = set(draft.get("kept_current", [])) if draft.get("redo") else set()
    answers = {key: value for key, value in draft["answers"].items() if key not in kept}
    result = apply_answers(base, answers)
    for key in LEGACY_PROFILE_KEYS:
        result.pop(key, None)
    return result


def final_problems(profile: dict) -> list[str]:
    """Titles of required fields the final profile still lacks."""
    keys = missing_fields(profile)
    return [item.title for item in FIELDS if item.key in keys]


def with_hh_roles(draft: dict, selection: Mapping) -> dict:
    result = copy.deepcopy(draft)
    result.update(hh_roles=list(selection.get("roles") or []),
                  hh_roles_source=str(selection.get("source") or ""), updated_at=utcnow())
    return result


def target_role_names(draft: dict) -> list[str]:
    value = FIELDS[_FIELD_INDEX["target_roles"]].read(effective_profile(draft))
    return list(value or [])


def redo_roles_changed(draft: dict) -> bool:
    def folded(values):
        return {x.strip().casefold() for x in values if isinstance(x, str)}
    return bool(draft.get("redo")) and folded(target_role_names(draft)) != folded(
        draft.get("original_target_roles", FIELDS[_FIELD_INDEX["target_roles"]].read(draft["profile"]) or []))


# --------------------------- profile key ---------------------------

def key_base(profile: Mapping) -> str:
    """Latin letters and digits of the first usable target role (or headline), two words max."""
    roles = profile.get("target_roles") if isinstance(profile.get("target_roles"), list) else []
    for value in [*roles, profile.get("headline")]:
        if not isinstance(value, str):
            continue
        words = re.findall(r"[a-z0-9]+", value.lower())[:2]
        key = "_".join(words)[:16].rstrip("_")
        if key:
            return key
    return "profile"


def unique_key(base: str, taken: Callable[[str], bool], limit: int = 1000) -> str:
    for number in range(1, limit + 1):
        key = base if number == 1 else f"{base}_{number}"
        if key.casefold() == "local" or key.startswith("_") or is_windows_reserved(key) or taken(key):
            continue
        return key
    raise ValueError("no free profile key")


# --------------------------- rendering ---------------------------

def _chunk(buttons: list[tuple[str, str]], *, two_columns: bool = False) -> list[list[tuple[str, str]]]:
    """Rows of buttons; `two_columns` keeps a long list of long options (the spheres) two to a row."""
    if not buttons:
        return []
    longest = max(len(label) for label, _ in buttons)
    size = 4 if longest <= 6 else 2 if longest <= 16 or two_columns else 1
    return [buttons[i:i + size] for i in range(0, len(buttons), size)]


def _fi(item: Field) -> int:
    return _FIELD_INDEX[item.key]


def _current_field(draft: dict) -> Field:
    return FIELDS[_FIELD_INDEX[draft["field"]]]


def _skip_allowed(draft: dict, item: Field) -> bool:
    return draft["attempts"].get(item.key, 0) >= item.max_attempts


def _tail_rows(draft: dict, item: Field) -> list[list[tuple[str, str]]]:
    rows = []
    if _skip_allowed(draft, item):
        rows.append([(LABEL_SKIP_FOR_NOW, f"{PREFIX}x:{_fi(item)}:{_SKIP_FOR_NOW}")])
    if draft["return_to_summary"]:
        rows.append([(LABEL_BACK_TO_SUMMARY, CB_FIX_BACK)])
    rows.append([(LABEL_CANCEL, CB_CANCEL)])
    return rows


def _prefill_value(draft: dict, item: Field) -> Any:
    """Value offered for confirmation: the answer, a stored suggestion, or what the CV gave."""
    if item.key in SUGGESTED_FIELDS and item.key not in draft["answers"] and not draft.get("redo"):
        entry = draft["suggested"].get(item.key)
        return list(entry["items"]) if entry and entry["items"] else None
    value = (item.prefill or item.read)(effective_profile(draft))
    return None if value is None or value == [] else value


def _render(item: Field, value: Any) -> str | None:
    try:
        return item.render(value)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        return None


def _names(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    names = [x.get("name") if isinstance(x, dict) else x for x in value]
    return names if all(isinstance(x, str) for x in names) else None


def _suggestion_choice(draft: dict, item: Field) -> tuple[list[str], Any] | None:
    """(new suggestion, current answer) when a refreshed suggestion differs from the answer already given."""
    if item.key not in SUGGESTED_FIELDS or (item.key not in draft["answers"] and not draft.get("redo")):
        return None
    entry = draft["suggested"].get(item.key)
    if not entry or not entry["pending"] or not entry["items"]:
        return None
    current = draft["answers"].get(item.key, item.read(draft["profile"]))
    if not prefill_text(item, effective_profile(draft), current) or not is_filled(item, current):
        return None
    names = _names(current)
    if names is not None and [x.casefold() for x in names] == [x.casefold() for x in entry["items"]]:
        return None
    return list(entry["items"]), current


def field_view(draft: dict, refs: Refs) -> Msg:
    item = _current_field(draft)
    eff = effective_profile(draft)
    choice = _suggestion_choice(draft, item)
    value = choice[0] if choice else _prefill_value(draft, item)
    if draft.get("redo") and not choice and not is_filled(item, value, refs):
        value = None
    prefill = None if value is None else prefill_text(item, eff, value)
    text = question_text(item, eff, value, redo=bool(draft.get("redo")))
    if choice:
        current = prefill_text(item, eff, choice[1]) or _render(item, choice[1]) or "—"
        text += f"\nСейчас: {current}."
    elif prefill and "{prefill}" not in item.question:
        source = "Сейчас" if item.key in draft["answers"] or draft.get("redo") else "Из резюме я понял"
        text += f"\n{source}: {prefill}."
    buttons = []
    if item.options is not None:
        for index, option in enumerate(item.options()):
            if item.multi:
                selected = _toggle_values(draft, item)
                concrete = [o.value for o in item.options() if o.value != FORMAT_ANY]
                chosen = all(x in selected for x in concrete) if option.value == FORMAT_ANY else option.value in selected
                label = ("✅ " if chosen else "☐ ") + option.label
            else:
                chosen = value is not None and type(value) is type(option.value) and value == option.value
                label = ("✅ " if chosen else "") + option.label
            buttons.append((label, f"{PREFIX}o:{_fi(item)}:{index}"))
    rows = _chunk(buttons, two_columns=item.multi and len(buttons) > 8)
    if item.multi:
        rows += [[("Далее", f"{PREFIX}x:{_fi(item)}:next")]]
        if asks_text(item):
            text += f"\n{TEXT_TYPE_HINT}."
            rows += [[(LABEL_OTHER, f"{PREFIX}x:{_fi(item)}:{_WRITE_OTHER}")]]
        rows += [[(option.label, f"{PREFIX}x:{_fi(item)}:{_EXTRA_CODES[option.value]}")]
                 for option in item.extra_buttons if option.value == BUTTON_SKIP]
        current = item.read(effective_profile(draft))
        if draft.get("redo") and is_filled(item, current, refs):
            rows += [[(LABEL_KEEP_CURRENT, f"{PREFIX}x:{_fi(item)}:{_KEEP_CURRENT}")]]
        return Msg(text, rows + _tail_rows(draft, item))
    extras = []
    if choice:
        extras += [(LABEL_TAKE_SUGGESTION, f"{PREFIX}x:{_fi(item)}:{_TAKE_SUGGESTION}"),
                   (LABEL_KEEP_CURRENT, f"{PREFIX}x:{_fi(item)}:{_KEEP_CURRENT}")]
    extra_values = [option.value for option in item.extra_buttons]
    for option in item.extra_buttons:
        if option.value == BUTTON_CONFIRM and (not prefill or choice):
            continue
        label = LABEL_KEEP_CURRENT if draft.get("redo") and option.value == BUTTON_CONFIRM else option.label
        extras.append((label, f"{PREFIX}x:{_fi(item)}:{_EXTRA_CODES[option.value]}"))
    if prefill and not choice and BUTTON_CONFIRM not in extra_values:
        extras.append((LABEL_KEEP_CURRENT if draft.get("redo") else LABEL_CONFIRM, f"{PREFIX}x:{_fi(item)}:{_EXTRA_CODES[BUTTON_CONFIRM]}"))
    rows += _chunk(extras)
    if asks_text(item):
        text += f"\n{TEXT_TYPE_HINT}."
    return Msg(text, rows + _tail_rows(draft, item))


def _followup_code(followup: Mapping) -> str | None:
    step = followup.get("step")
    try:
        if step == FOLLOWUP_TRANSLATION:
            ok = (isinstance(followup["roles"], list) and isinstance(followup["translations"], list)
                  and all(isinstance(x, str) for x in followup["roles"] + followup["translations"]))
            return "tr" if ok else None
        if step == FOLLOWUP_ADJACENT_PCT:
            roles, pcts = followup["roles"], followup["pcts"]
            ok = (isinstance(roles, list) and isinstance(pcts, list) and len(pcts) < len(roles)
                  and all(isinstance(x, str) for x in roles) and all(x in ADJACENT_PCT_OPTIONS for x in pcts))
            return f"ap{len(pcts)}" if ok else None
        if step == FOLLOWUP_RELOCATION_COUNTRIES:
            return "rc"
        if step == FOLLOWUP_CURRENCY:
            amount = followup["amount"]
            return "cu" if type(amount) in (int, float) and amount > 0 else None
        if step == FOLLOWUP_CONFIRM_AMOUNT:
            return "ca" if isinstance(followup["plank"], dict) else None
        if step == FOLLOWUP_LANGUAGE_LEVEL:
            pairs = followup["pairs"]
            if not isinstance(pairs, list) or not all(
                    isinstance(p, list) and len(p) == 2 and isinstance(p[0], str)
                    and (p[1] is None or p[1] in LANGUAGE_LEVELS) for p in pairs):
                return None
            index = next((i for i, pair in enumerate(pairs) if pair[1] is None), None)
            return None if index is None else f"ll{index}"
    except (KeyError, TypeError):
        return None
    return None


def _spec(item: Field, step: str):
    return next(spec for spec in item.followups if spec.step == step)


def followup_view(draft: dict) -> Msg:
    item = _current_field(draft)
    followup = draft["followup"]
    step = followup["step"]
    code = _followup_code(followup)
    spec = _spec(item, step)

    def cb(index):
        return f"{PREFIX}f:{_fi(item)}:{code}:{index}"

    labels: list[str] = []
    if step == FOLLOWUP_TRANSLATION:
        value = ", ".join(followup["translations"])
        labels = list(_TRANSLATION_OPTIONS)
    elif step == FOLLOWUP_ADJACENT_PCT:
        value = followup["roles"][len(followup["pcts"])]
    elif step == FOLLOWUP_CONFIRM_AMOUNT:
        value = _render(item, followup["plank"]) or ""
    elif step == FOLLOWUP_LANGUAGE_LEVEL:
        value = next(pair[0] for pair in followup["pairs"] if pair[1] is None)
    else:
        value = ""
    if spec.options is not None:
        labels = [option.label for option in spec.options()]
    text = spec.question.replace("{value}", str(value))
    if spec.typed:
        text += f"\n{TEXT_TYPE_HINT}."
    rows = _chunk([(label, cb(index)) for index, label in enumerate(labels)])
    return Msg(text, rows + _tail_rows(draft, item))


def summary_view(draft: dict, refs: Refs) -> Msg:
    eff = effective_profile(draft)
    values = summary_values(draft)
    changed = redo_roles_changed(draft)
    attempted = ("hh_roles_basis" in draft and
                 {x.strip().casefold() for x in target_role_names(draft)} ==
                 {x.strip().casefold() for x in draft["hh_roles_basis"]})
    if changed:
        roles = ("Роли HH будут подобраны." if not attempted else
                 roles_line(draft["hh_roles"]) if draft["hh_roles"] else
                 "Не удалось подобрать роли HH; прежние роли сохранятся.")
    else:
        roles = ("Роли HH не изменятся; редактируй их в /panel → ⚙️ Настройки → 👔 Роли"
                 if draft.get("redo") else roles_line(draft["hh_roles"]))
    lines = ["Вот твой профиль:", *summary_lines(values, eff, refs), "", roles]
    warning = roles_warning(draft["hh_roles_source"]) if (not draft.get("redo") or (changed and attempted and draft["hh_roles"])) and draft["hh_roles_source"] != "llm" else ""
    if warning:
        lines.append(warning)
    rows = []
    if can_finish(values, eff, refs):
        lines.append("\nВсё верно?")
        rows.append([(LABEL_FINISH, f"{CB_FINISH}:{draft['id']}")])
    else:
        lines.append("\nНе заполнено: " + ", ".join(missing_titles(draft, refs))
                     + ". Заполни через «Исправить поле» — без этого профиль не сохранить.")
    rows.append([(LABEL_FIX, CB_FIX)])
    if warning or changed:
        rows.append([(LABEL_REROLES, f"{CB_REROLES}:{draft['id']}")])
    rows.append([(LABEL_CANCEL, CB_CANCEL)])
    return Msg("\n".join(lines), rows)


def summary_messages(draft: dict, refs: Refs) -> list[Msg]:
    """Full source letters first, then the compact summary with its correction buttons."""
    samples = summary_values(draft).get("letter_samples") or []
    messages = []
    for index, sample in enumerate(samples, 1):
        text = f"Образец письма {index}:\n\n{sample}"
        messages.extend(Msg(text[start:start + 4096]) for start in range(0, len(text), 4096))
    messages.append(summary_view(draft, refs))
    return messages


def fix_pick_view(draft: dict) -> Msg:
    buttons = [(item.title, f"{PREFIX}fp:{_fi(item)}") for item in active_fields(effective_profile(draft))]
    return Msg("Какое поле исправить?", _chunk(buttons) + [[("Назад", CB_FIX_BACK)]])


def current_view(draft: dict, refs: Refs) -> list[Msg]:
    if draft["step"] == STEP_SUMMARY:
        return summary_messages(draft, refs)
    if draft["step"] == STEP_FIX_PICK:
        return [fix_pick_view(draft)]
    return [followup_view(draft) if draft["followup"] else field_view(draft, refs)]


def cancel_view(draft: dict) -> Msg:
    text = ("Удалить черновик анкеты? Ответы пропадут." if draft.get("redo")
            else "Удалить черновик анкеты? Ответы и загруженное CV пропадут.")
    return Msg(text,
               [[("Да, удалить черновик", f"{CB_CANCEL_YES}:{draft['id']}")], [("Назад", CB_BACK)]])


def existing_view() -> Msg:
    return Msg("У тебя есть незаконченная анкета.", [[("Продолжить", CB_CONTINUE)], [(LABEL_CANCEL, CB_CANCEL)]])


def corrupt_view() -> Msg:
    return Msg(TEXT_CORRUPT, [[("Начать заново", CB_NEW)]])


# --------------------------- transitions ---------------------------

def _copy(draft: dict) -> dict:
    result = copy.deepcopy(draft)
    result["updated_at"] = utcnow()
    return result


def _clear_hints(draft: dict) -> None:
    draft.update(hints=[], hint_base=None, title_override=None)
    draft.pop("toggles", None)


def _toggle_values(draft: dict, item: Field) -> list:
    if draft.get("toggles") is not None:
        return list(draft["toggles"])
    value = draft["answers"].get(item.key, _prefill_value(draft, item))
    if not isinstance(value, list):
        value = item.read(effective_profile(draft))
    choices = [o.value for o in item.options() if o.value != FORMAT_ANY]
    return [choice for choice in choices if isinstance(value, list) and choice in value]


def _suggestion_basis(draft: dict, key: str) -> list[str]:
    """Roles a suggestion depends on: target roles (adjacent roles); target + adjacent roles (keywords)."""
    roles = target_role_names(draft)
    if key == "adjacent_roles":
        return roles
    adjacent = FIELDS[_FIELD_INDEX["adjacent_roles"]].read(effective_profile(draft)) or []
    folded = {role.casefold() for role in roles}
    return roles + [item["name"] for item in adjacent if item["name"].casefold() not in folded]


def _prepare(draft: dict, key: str, refs: Refs, assist) -> None:
    """Fetch suggestions for a field before it is asked; again only when the roles they depend on changed.

    A refreshed suggestion for an already answered field is marked `pending`: the field then offers the
    new suggestion next to the current answer instead of overwriting it.
    """
    if key not in SUGGESTED_FIELDS:
        return
    basis = _suggestion_basis(draft, key)
    entry = draft["suggested"].get(key)
    if entry is not None and [x.casefold() for x in entry["basis"]] == [x.casefold() for x in basis]:
        return
    if key == "adjacent_roles":
        suggestion = assist.suggest_adjacent(basis, draft["profile"]) or []
    else:
        suggestion = _keyword_suggestion(draft, basis, refs, assist)
    draft["suggested"][key] = {"items": list(suggestion), "basis": basis,
                               "pending": key in draft["answers"] or bool(draft.get("redo"))}


def _keyword_suggestion(draft: dict, names: list[str], refs: Refs, assist) -> list[str]:
    """LLM keyword suggestion; on failure the CV's own keywords that pass the keyword checks."""
    key = "filter_keywords"
    suggestion = assist.suggest_keywords(names, draft["profile"])
    if not suggestion:
        suggestion = []
        limit = FIELDS[_FIELD_INDEX[key]].list_limit
        for item in draft["profile"].get("filter_keywords") or []:
            if not isinstance(item, str):
                continue
            parsed = parse_list(item, limit=1)
            if (not isinstance(parsed, Reject) and len(parsed) == 1
                    and not isinstance(validate_keywords(parsed, refs.generic_keywords), Reject)
                    and parsed[0].casefold() not in {x.casefold() for x in suggestion}):
                suggestion.append(parsed[0])
        suggestion = suggestion[:limit] if limit else suggestion
    return suggestion


def _ask(draft: dict, key: str, refs: Refs, assist) -> list[Msg]:
    draft.update(step=STEP_FIELD, field=key, followup=None)
    _clear_hints(draft)
    _prepare(draft, key, refs, assist)
    item = _current_field(draft)
    if item.multi:
        draft["toggles"] = _toggle_values(draft, item)
    return [field_view(draft, refs)]


def next_field_key(draft: dict) -> str | None:
    done = set(draft["answers"]) | set(draft["skipped"])
    profile = effective_profile(draft)
    fields = active_fields(profile) if draft.get("redo") else question_fields(profile)
    return next((item.key for item in fields if item.key not in done), None)


def _go_on(draft: dict, refs: Refs, assist) -> list[Msg]:
    if draft["return_to_summary"]:
        draft["return_to_summary"] = False
        return _to_summary(draft, refs)
    key = next_field_key(draft)
    if key is None:
        return _to_summary(draft, refs)
    return _ask(draft, key, refs, assist)


def _to_summary(draft: dict, refs: Refs) -> list[Msg]:
    draft.update(step=STEP_SUMMARY, field=None, followup=None, return_to_summary=False)
    _clear_hints(draft)
    return summary_messages(draft, refs)


def start(draft: dict, refs: Refs, assist) -> Result:
    result = _copy(draft)
    return Result(result, _go_on(result, refs, assist))


def _accept(draft: dict, item: Field, value: Any, refs: Refs, assist, notice: str = "") -> list[Msg]:
    draft["kept_current"] = [key for key in draft.get("kept_current", []) if key != item.key]
    draft["answers"][item.key] = value
    draft["skipped"] = [key for key in draft["skipped"] if key != item.key]
    draft["attempts"].pop(item.key, None)
    entry = draft["suggested"].get(item.key)
    if entry:
        entry["pending"] = False
    draft["followup"] = None
    _clear_hints(draft)
    messages = _go_on(draft, refs, assist)
    return ([Msg(notice)] if notice else []) + messages


def _reject(draft: dict, item: Field, reject: Reject, refs: Refs,
            keep_titles: list[str] | None = None) -> list[Msg]:
    """Count a failed attempt; offer hint buttons and, after an LLM title verdict, «Это должность, оставить».

    A rejection at a follow-up that does not ask for typed text (`FollowUpSpec.typed`) returns to the field's main
    question, where the answer can be typed.
    """
    followup = draft["followup"]
    back = followup is not None and not _spec(item, followup["step"]).typed
    if back:
        draft["followup"] = None
    draft["attempts"][item.key] = draft["attempts"].get(item.key, 0) + 1
    draft["hints"] = [x for x in reject.suggestions if isinstance(x, str)]
    # A list answer rejected because of one item: a hint button (`on_button`, kind "g") or a single typed item
    # (`_with_base`) replaces only that item. A rejection without such an item (empty input, a link, too many
    # items) keeps the list remembered earlier for this field.
    if reject.index is not None and 0 <= reject.index < len(reject.items):
        draft["hint_base"] = {"items": list(reject.items), "index": reject.index}
    draft["title_override"] = list(keep_titles) if keep_titles else None
    text = reject.reason + (f"\nНапример: {reject.example}" if reject.example else "")
    hints = [(hint, f"{PREFIX}g:{_fi(item)}:{index}") for index, hint in enumerate(draft["hints"])]
    rows = _chunk(hints)
    if keep_titles:
        rows.append([(LABEL_KEEP_TITLES, f"{PREFIX}x:{_fi(item)}:{_KEEP_TITLES}")])
    if back or item.multi:
        return [Msg(text, rows), field_view(draft, refs)]
    return [Msg(text, rows + _tail_rows(draft, item))]


def _title_reject(bad: list[str], items: list[str]) -> Reject:
    good = [x for x in items if x not in bad]
    reason = ("Это не похоже на название должности: " + ", ".join(bad)
              + ". Напиши должности так, как они называются в вакансиях.")
    return Reject(reason, ", ".join(good))


def _finalize(draft: dict, item: Field, value: Any, refs: Refs, assist, check: bool) -> list[Msg]:
    """Kind-specific steps after a value was entered (parsed or confirmed), then store it.

    `list_limit` bounds what the user enters; the role translation is added on top of it later (≤ 2 × limit).
    """
    if isinstance(value, list) and item.list_limit is not None and len(value) > item.list_limit:
        return _reject(draft, item, list_limit_reject(item.list_limit), refs)
    if item.key in ("target_roles", "adjacent_roles") and isinstance(value, list) and value \
            and all(isinstance(x, str) for x in value):
        if check:
            bad = assist.check_titles(value)
            if bad:
                return _reject(draft, item, _title_reject(bad, value), refs, keep_titles=value)
        if item.key == "adjacent_roles":
            draft["followup"] = {"step": FOLLOWUP_ADJACENT_PCT, "roles": list(value), "pcts": []}
            _clear_hints(draft)
            return [followup_view(draft)]
        translations = assist.translate(value)
        if translations is None:
            return _accept(draft, item, value, refs, assist, TEXT_NO_TRANSLATION)
        if not translations:
            # Every translation is already among the roles: nothing to confirm.
            return _accept(draft, item, value, refs, assist)
        draft["followup"] = {"step": FOLLOWUP_TRANSLATION, "roles": list(value),
                             "translations": list(translations)}
        _clear_hints(draft)
        return [followup_view(draft)]
    if not is_filled(item, value, refs):
        return _reject(draft, item, Reject("Не получилось принять такой ответ, попробуй ещё раз.", ""), refs)
    return _accept(draft, item, value, refs, assist)


def _start_followup(draft: dict, item: Field, followup: FollowUp) -> list[Msg]:
    if followup.step == FOLLOWUP_CURRENCY:
        state = {"step": followup.step, "amount": followup.value}
    elif followup.step == FOLLOWUP_CONFIRM_AMOUNT:
        state = {"step": followup.step, "plank": dict(followup.value)}
    elif followup.step == FOLLOWUP_LANGUAGE_LEVEL:
        state = {"step": followup.step, "pairs": [[name, level] for name, level in followup.value]}
    else:
        state = {"step": followup.step}
    draft["followup"] = state
    _clear_hints(draft)
    return [followup_view(draft)]


def _handle(draft: dict, item: Field, result: Any, refs: Refs, assist, check: bool) -> list[Msg]:
    if isinstance(result, Reject):
        return _reject(draft, item, result, refs)
    if isinstance(result, FollowUp):
        return _start_followup(draft, item, result)
    return _finalize(draft, item, result, refs, assist, check)


def _buttons_only(draft: dict, refs: Refs) -> Result:
    return Result(draft, [Msg(TEXT_BUTTONS_ONLY), *current_view(draft, refs)], changed=False)


def _with_base(draft: dict, text: str) -> str:
    """After a list answer was rejected because of one item, a single typed item replaces only that item.

    Several typed items are a new answer as a whole and forget the remembered list (`draft` is updated), so a
    later single item never merges into it. Text that is not a valid list keeps the remembered list.
    """
    base = draft.get("hint_base")
    if base is None:
        return text
    typed = parse_list(text, limit=None)
    if isinstance(typed, Reject):
        return text
    if len(typed) != 1:
        draft["hint_base"] = None
        return text
    items = list(base["items"])
    items[base["index"]] = typed[0]
    return ", ".join(items)


def _parse_refs(draft: dict, refs: Refs) -> Refs:
    """References for parsing this draft's answers: a country rejection shows the profile's own country.

    Only a country the reference recognises is used (a city or junk from the CV is not an example).
    """
    country = FIELDS[_FIELD_INDEX["location_country"]].read(effective_profile(draft))
    resolved = resolve_country(country, refs) if isinstance(country, str) and country.strip() else None
    if not isinstance(resolved, str):
        return refs
    return replace(refs, country_example=country_display(refs, resolved))


def on_text(draft: dict, text: str, refs: Refs, assist) -> Result:
    """Handle a free-text answer; only the field step consumes text."""
    if draft["step"] != STEP_FIELD:
        return Result(draft, current_view(draft, refs), changed=False)
    result = _copy(draft)
    item = _current_field(result)
    followup = result["followup"]
    if followup is None:
        if not asks_text(item):
            return _buttons_only(draft, refs)
        if item.multi:
            return _typed_toggles(result, item, text, refs)
        value = parse_answer(item, _with_base(result, text), _parse_refs(result, refs))
        return Result(result, _handle(result, item, value, refs, assist, True))
    step = followup["step"]
    if step == FOLLOWUP_TRANSLATION:
        corrected = parse_list(text, limit=item.list_limit)
        if isinstance(corrected, Reject):
            return Result(result, _reject(result, item, corrected, refs))
        return Result(result, _accept(result, item, merge_roles(followup["roles"], corrected), refs, assist))
    if step == FOLLOWUP_RELOCATION_COUNTRIES:
        value = parse_answer(item, _with_base(result, text), _parse_refs(result, refs))
        return Result(result, _handle(result, item, value, refs, assist, False))
    if step == FOLLOWUP_CURRENCY:
        code = text.strip().upper()
        if code in PLANK_CURRENCIES:
            return Result(result, _handle(result, item, salary_with_currency(followup["amount"], code, refs),
                                          refs, assist, False))
    return _buttons_only(draft, refs)


def _typed_toggles(draft: dict, item: Field, text: str, refs: Refs) -> Result:
    """A typed answer on a multi-choice step: recognised items are switched on, the rest is named as not
    recognised (never stored); the options are shown again."""
    value = parse_answer(item, text, refs)
    if isinstance(value, Reject):
        return Result(draft, _reject(draft, item, value, refs))
    selected = _toggle_values(draft, item)
    choices = [o.value for o in item.options()]
    draft["toggles"] = [x for x in choices if x in selected or x in value.values]
    return Result(draft, [Msg(value.notice), field_view(draft, refs)])


def _skip_field(draft: dict, item: Field, refs: Refs, assist) -> Result:
    notice = ""
    if item.key == "target_domains" and item.key not in draft["answers"]:
        # Spheres from the CV that match no sphere code stay in the profile text but never count: say so.
        unknown = unrecognised_domains(draft["profile"])
        if unknown:
            notice = ("Из резюме не распознал сферы: " + ", ".join(f"«{x}»" for x in unknown)
                      + " — в оценке они не учитываются.")
    draft["answers"].pop(item.key, None)
    draft["attempts"].pop(item.key, None)
    if item.key not in draft["skipped"]:
        draft["skipped"].append(item.key)
    _clear_hints(draft)
    messages = _go_on(draft, refs, assist)
    return Result(draft, ([Msg(notice)] if notice else []) + messages)


def _parse_data(data: str) -> list[str]:
    return data[len(PREFIX):].split(":") if data.startswith(PREFIX) else []


def _index(value: str, size: int) -> int | None:
    if not value.isdigit():
        return None
    index = int(value)
    return index if index < size else None


def _stale(draft: dict, refs: Refs) -> Result:
    return Result(draft, current_view(draft, refs), stale=True, changed=False)


def on_button(draft: dict, data: str, refs: Refs, assist) -> Result:
    """Handle a step button (`oform:o|x|g|f|fp:...`, `oform:fix`, `oform:fpb`)."""
    parts = _parse_data(data)
    result = _copy(draft)
    if parts == ["fix"]:
        if draft["step"] != STEP_SUMMARY:
            return _stale(draft, refs)
        result["step"] = STEP_FIX_PICK
        return Result(result, [fix_pick_view(result)])
    if parts == ["fpb"]:
        fixing = draft["step"] == STEP_FIELD and draft["return_to_summary"]
        if draft["step"] != STEP_FIX_PICK and not fixing:
            return _stale(draft, refs)
        return Result(result, _to_summary(result, refs))
    if len(parts) < 2 or _index(parts[1], len(FIELDS)) is None:
        return _stale(draft, refs)
    item = FIELDS[int(parts[1])]
    kind = parts[0]
    if kind == "fp":
        if (len(parts) != 2 or draft["step"] != STEP_FIX_PICK
                or item not in active_fields(effective_profile(draft))):
            return _stale(draft, refs)
        result["attempts"].pop(item.key, None)
        result["return_to_summary"] = True
        return Result(result, _ask(result, item.key, refs, assist))
    if draft["step"] != STEP_FIELD or draft["field"] != item.key:
        return _stale(draft, refs)
    followup = result["followup"]
    if kind == "g" and len(parts) == 3:
        index = _index(parts[2], len(draft["hints"]))
        if index is None:
            return _stale(draft, refs)
        hint = draft["hints"][index]
        base = draft.get("hint_base")
        if base is not None:
            items = list(base["items"])
            items[base["index"]] = hint
            hint = ", ".join(items)
        return on_text(draft, hint, refs, assist)
    if kind == "x" and len(parts) == 3:
        code = parts[2]
        if code == _SKIP_FOR_NOW:
            if not _skip_allowed(draft, item):
                return _stale(draft, refs)
            if item.key not in result["skipped"]:
                result["skipped"].append(item.key)
            result["followup"] = None
            _clear_hints(result)
            return Result(result, _go_on(result, refs, assist))
        if followup is not None:
            return _stale(draft, refs)
        if code == "next":
            if not item.multi:
                return _stale(draft, refs)
            value = _toggle_values(result, item)
            return Result(result, _handle(result, item, item.validate(value, refs), refs, assist, False))
        if code == _KEEP_CURRENT and draft.get("redo"):
            value = item.read(effective_profile(draft))
            if not prefill_text(item, effective_profile(draft), value) or not is_filled(item, value, refs):
                return _stale(draft, refs)
            keep_base = item.key not in draft["answers"] or item.key in draft.get("kept_current", [])
            messages = _accept(result, item, copy.deepcopy(value), refs, assist)
            if keep_base:
                result["kept_current"].append(item.key)
            return Result(result, messages)
        if item.multi:
            if code == _WRITE_OTHER and asks_text(item):
                return Result(draft, [Msg(TEXT_WRITE_OTHER)], changed=False)
            if code == _EXTRA_CODES[BUTTON_SKIP] and any(o.value == BUTTON_SKIP for o in item.extra_buttons):
                return _skip_field(result, item, refs, assist)
            return _stale(draft, refs)
        if code == _KEEP_TITLES:
            override = draft.get("title_override")
            if not override:
                return _stale(draft, refs)
            return Result(result, _finalize(result, item, list(override), refs, assist, False))
        choice = _suggestion_choice(draft, item)
        if code in (_TAKE_SUGGESTION, _KEEP_CURRENT):
            if choice is None:
                return _stale(draft, refs)
            value = choice[0] if code == _TAKE_SUGGESTION else choice[1]
            return Result(result, _finalize(result, item, copy.deepcopy(value), refs, assist, False))
        allowed = {_EXTRA_CODES[option.value] for option in item.extra_buttons}
        prefill = _prefill_value(draft, item)
        if choice is not None:
            allowed.discard(_EXTRA_CODES[BUTTON_CONFIRM])
        elif prefill is not None:
            allowed.add(_EXTRA_CODES[BUTTON_CONFIRM])
        if code not in allowed:
            return _stale(draft, refs)
        if code == _EXTRA_CODES[BUTTON_CONFIRM]:
            if prefill is None:
                return _stale(draft, refs)
            if draft.get("redo") and is_filled(item, prefill, refs):
                keep_base = item.key not in draft["answers"] or item.key in draft.get("kept_current", [])
                messages = _accept(result, item, copy.deepcopy(prefill), refs, assist)
                if keep_base:
                    result["kept_current"].append(item.key)
                return Result(result, messages)
            if prefill == draft["answers"].get(item.key) and is_filled(item, prefill, refs):
                # Fix mode: the stored answer is kept as is; it is not new input (no limit, no new translation).
                return Result(result, _accept(result, item, copy.deepcopy(prefill), refs, assist))
            return Result(result, _finalize(result, item, copy.deepcopy(prefill), refs, assist, False))
        if code == _EXTRA_CODES[BUTTON_NONE]:
            return Result(result, _finalize(result, item, [], refs, assist, False))
        return _skip_field(result, item, refs, assist)
    if kind == "o" and len(parts) == 3:
        if followup is not None or item.options is None:
            return _stale(draft, refs)
        options = item.options()
        index = _index(parts[2], len(options))
        if index is None:
            return _stale(draft, refs)
        if item.multi:
            selected = _toggle_values(result, item)
            choices = [o.value for o in options if o.value != FORMAT_ANY]
            value = options[index].value
            if value == FORMAT_ANY:
                selected = [] if all(x in selected for x in choices) else choices
            elif value in selected:
                selected.remove(value)
            else:
                selected.append(value)
            result["toggles"] = [x for x in choices if x in selected]
            return Result(result, [field_view(result, refs)], edit=True)
        validate = item.validate or (lambda value, _refs: value)
        return Result(result, _handle(result, item, validate(options[index].value, refs), refs, assist, False))
    if kind == "f" and len(parts) == 4:
        if followup is None or _followup_code(followup) != parts[2]:
            return _stale(draft, refs)
        return _followup_button(draft, result, item, parts[3], refs, assist)
    return _stale(draft, refs)


def _followup_button(draft: dict, result: dict, item: Field, raw: str, refs: Refs, assist) -> Result:
    followup = result["followup"]
    step = followup["step"]
    spec = _spec(item, step)
    size = len(_TRANSLATION_OPTIONS) if step == FOLLOWUP_TRANSLATION else len(spec.options()) if spec.options else 0
    index = _index(raw, size)
    if index is None:
        return _stale(draft, refs)
    if step == FOLLOWUP_TRANSLATION:
        value = (merge_roles(followup["roles"], followup["translations"]) if index == 0
                 else list(followup["roles"]))
        return Result(result, _accept(result, item, value, refs, assist))
    option = spec.options()[index].value
    if step == FOLLOWUP_ADJACENT_PCT:
        followup["pcts"].append(option)
        if len(followup["pcts"]) < len(followup["roles"]):
            return Result(result, [followup_view(result)])
        value = adjacent_with_pct(zip(followup["roles"], followup["pcts"], strict=True))
        return Result(result, _handle(result, item, value, refs, assist, False))
    if step == FOLLOWUP_CURRENCY:
        return Result(result, _handle(result, item, salary_with_currency(followup["amount"], option, refs),
                                      refs, assist, False))
    if step == FOLLOWUP_CONFIRM_AMOUNT:
        if option != "yes":
            result["followup"] = None
            _clear_hints(result)
            return Result(result, [field_view(result, refs)])
        plank = followup["plank"]
        value = salary_with_currency(plank.get("amount"), plank.get("currency"), refs, confirmed=True)
        return Result(result, _handle(result, item, value, refs, assist, False))
    if step == FOLLOWUP_LANGUAGE_LEVEL:
        pairs = followup["pairs"]
        position = next(i for i, pair in enumerate(pairs) if pair[1] is None)
        pairs[position][1] = option
        if any(pair[1] is None for pair in pairs):
            return Result(result, [followup_view(result)])
        return Result(result, _handle(result, item, format_languages((n, lv) for n, lv in pairs),
                                      refs, assist, False))
    return _stale(draft, refs)

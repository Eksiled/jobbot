"""The person's voice — ONE per installation, shared by all profiles (#193, decision of 17.11).

The manner of writing, its samples and the voice rules used to live in each profile's `style` (#190). A person writes the
same way whatever the profile, so the record is now one `kv` row `person_voice` (JSON):
`{"version": 1, "manner": {...fields + stats + updated_at}, "voice_rules": [{text, status, at}], "samples": [str]}`.
The record is deliberately «style-shaped»: `core.letter_manner.manner_from_style` and the `core.voice_rules` readers work on
it unchanged. `letter_include_salary` stays per profile and is not part of it.

Pure planning of the one-time move from profiles (`plan_migration`) + thin kv helpers. No Telegram, no profile files.
Old `style.manner` / `style.voice_rules` in profile YAML are NOT rewritten and no longer read (reversible, nothing lost).
"""
from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from core.letter_manner import manner_from_dict, manner_to_dict
from core.voice_rules import voice_rules_from_style, with_decisions

_LOG = logging.getLogger("jobbot")

KEY = "person_voice"
CURSOR_KEY = "voice_learn_cursor"            # one cursor for the person: send time of the newest analysed edited letter
TOLD_KEY = "voice_learn_nomanner_told"
VERSION = 1
_warned_raw = None

# kv keys of the per-profile era (#190), removed after a successful move
OLD_SAMPLES_PREFIX = "manner_samples:"
OLD_CURSOR_PREFIX = "voice_learn_cursor:"
OLD_TOLD_PREFIX = "voice_learn_nomanner_told:"


def load(db) -> dict:
    """The saved voice, or `{}` when there is none or the record is broken (logged, never raises)."""
    raw = db.get_meta(KEY)
    if raw is None:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        data = None
    if not isinstance(data, dict) or data.get("version") != VERSION:
        global _warned_raw
        if raw != _warned_raw:                  # one WARN per distinct broken value, not per letter
            _warned_raw = raw
            _LOG.warning("[person_voice] the saved voice record is broken; letters go without the manner")
        return {}
    return data


def save(db, voice: Mapping[str, Any]) -> None:
    db.set_meta(KEY, json.dumps({**voice, "version": VERSION}, ensure_ascii=False))


def exists(db) -> bool:
    return db.get_meta(KEY) is not None


def samples(voice: Mapping[str, Any]) -> list[str] | None:
    """Saved masked manner samples or None."""
    data = voice.get("samples") if isinstance(voice, Mapping) else None
    return list(data) if isinstance(data, list) and data and all(isinstance(x, str) and x for x in data) else None


NUMBERS_KEY = "numbers_mode"        # #256: how letters treat the numbers of the CV; absent/unknown = story
MODE_STORY = "story"                # «рассказ»: no CV numbers, a specialisation/case in one phrase (default for everyone)
MODE_NUMBERS = "numbers"            # «цифры»: concrete achievements and metrics from the profile
NUMBERS_MODES = (MODE_STORY, MODE_NUMBERS)


def numbers_mode(voice: Mapping[str, Any] | None) -> str:
    """The letters' numbers mode of the voice; a missing or broken field means «рассказ» (no migration needed)."""
    value = voice.get(NUMBERS_KEY) if isinstance(voice, Mapping) else None
    return value if value in NUMBERS_MODES else MODE_STORY


def with_numbers_mode(voice: Mapping[str, Any], mode: str) -> dict | None:
    """Voice with the numbers mode set (manner, samples and rules stay); None for an unknown mode."""
    if mode not in NUMBERS_MODES:
        return None
    return {**voice, NUMBERS_KEY: mode}


def with_manner(voice: Mapping[str, Any], manner_record: dict, new_samples: list[str]) -> dict:
    """Voice with a new manner + samples; the voice rules stay."""
    return {**voice, "manner": manner_record, "samples": list(new_samples)}


def with_rule_decisions(voice: Mapping[str, Any], decisions, at: str) -> dict:
    return {**voice, "voice_rules": with_decisions(voice, decisions, at)}


# ------------------------------------------------------------------ one-time move from profiles

@dataclass(frozen=True)
class Candidate:
    """A distinct manner found in profiles: which profiles have it, and its freshest record."""
    keys: tuple[str, ...]
    record: dict
    updated_at: str
    source: str = ""        # the profile whose record is the freshest: its samples belong to this manner


@dataclass(frozen=True)
class Plan:
    candidates: list[Candidate] = field(default_factory=list)   # distinct manners, freshest first; >1 means a conflict
    rules: list[dict] = field(default_factory=list)             # voice rules of all profiles merged
    old_cursors: dict[str, str] = field(default_factory=dict)

    @property
    def empty(self) -> bool:
        return not self.candidates and not self.rules


def _signature(raw: Any):
    manner = manner_from_dict(raw)
    return None if manner is None else tuple(sorted(manner_to_dict(manner).items()))


def _stamp(raw: Any) -> str:
    value = raw.get("updated_at") if isinstance(raw, Mapping) else None
    return value if isinstance(value, str) else ""


def merge_rules(styles: Mapping[str, Any]) -> list[dict]:
    """Voice rules of all styles without duplicates (same words = one rule); on a clash the later decision wins, so a
    `rejected` rule stays `rejected` if it is the newer one."""
    flat = sorted((r for style in styles.values() for r in voice_rules_from_style(style)), key=lambda r: r.at)
    merged: dict = {}
    for rule in flat:
        merged = {"voice_rules": with_decisions(merged, [(rule.text, rule.status)], rule.at)}
    return list(merged.get("voice_rules", []))


def plan_migration(styles: Mapping[str, Any], cursors: Mapping[str, str] | None = None) -> Plan:
    """Collect the manners and voice rules stored in `styles` ({profile key: style dict}). Pure.

    Profiles whose manners are equal (everything but `stats` / `updated_at`) form one candidate whose record is the
    freshest of the group. Broken manner records are skipped with a WARN (not a verdict, not silently).
    """
    groups: dict = {}
    for key in sorted(styles):
        style = styles[key]
        raw = style.get("manner") if isinstance(style, Mapping) else None
        if raw is None:
            continue
        sig = _signature(raw)
        if sig is None:
            _LOG.warning("[person_voice] profile %s has a broken style.manner; skipped in the move", key)
            continue
        groups.setdefault(sig, []).append((key, raw))
    candidates = []
    for items in groups.values():
        freshest = max(items, key=lambda item: _stamp(item[1]))
        candidates.append(Candidate(tuple(k for k, _ in items), dict(freshest[1]), _stamp(freshest[1]), freshest[0]))
    candidates.sort(key=lambda c: (c.updated_at, c.keys), reverse=True)
    old = {k: v for k, v in (cursors or {}).items() if isinstance(v, str) and v}
    return Plan(candidates, merge_rules(styles), old)


def build_voice(plan: Plan, chosen: int, samples_by_key: Mapping[str, list[str]]) -> dict:
    """The voice record for the chosen candidate (None-safe: no candidates -> rules only)."""
    voice: dict = {}
    if plan.candidates:
        pick = plan.candidates[chosen]
        voice["manner"] = pick.record
        for key in (pick.source, *pick.keys):
            if samples_by_key.get(key):
                voice["samples"] = list(samples_by_key[key])
                break
    if plan.rules:
        voice["voice_rules"] = plan.rules
    return voice


def common_cursor(old_cursors: Mapping[str, str]) -> str | None:
    """One cursor from the per-profile ones: the OLDEST, so no profile's edited letters are skipped (a re-read of already
    analysed pairs is harmless: their rules are in `known`)."""
    return min(old_cursors.values()) if old_cursors else None


def _retire_old_keys(db, styles: Mapping[str, Any], old_cursors: Mapping[str, str]) -> None:
    """Fold the per-profile cursors into the one `CURSOR_KEY` (oldest wins, an existing one is kept) and delete the
    per-profile kv keys of the #190 era. Called only when nothing is waiting for them (not in the «conflict» state)."""
    cursor = common_cursor(old_cursors)
    if cursor and db.get_meta(CURSOR_KEY) is None:
        db.set_meta(CURSOR_KEY, cursor)
    for k in styles:
        for prefix in (OLD_SAMPLES_PREFIX, OLD_CURSOR_PREFIX, OLD_TOLD_PREFIX):
            if db.get_meta(prefix + k) is not None:
                db.delete_meta(prefix + k)


def migrate(db, styles: Mapping[str, Any], chosen: int | None = None) -> tuple[str, Plan]:
    """Move per-profile voice data into the shared record. Idempotent: an existing record is never touched.

    Returns `(status, plan)`: `exists` (already moved or set by the person), `nothing` (no data in profiles),
    `done` (written), `conflict` (different manners and `chosen` not given/invalid: nothing written, the owner decides).
    Old per-profile kv keys are retired in every state except `conflict` — there the chosen manner may still need the
    samples of its profile, so they stay until the choice is made.
    """
    cursors = {k: v for k in styles if (v := db.get_meta(OLD_CURSOR_PREFIX + k))}
    if exists(db):
        _retire_old_keys(db, styles, cursors)
        return "exists", Plan()
    plan = plan_migration(styles, cursors)
    if plan.empty:
        _retire_old_keys(db, styles, cursors)
        return "nothing", plan
    if len(plan.candidates) > 1 and chosen is None:
        return "conflict", plan
    if chosen is not None and not 0 <= chosen < max(len(plan.candidates), 1):
        return "conflict", plan
    samples_by_key = {}
    for k in styles:
        raw = db.get_meta(OLD_SAMPLES_PREFIX + k)
        try:
            data = json.loads(raw) if raw else None
        except ValueError:
            data = None
        if isinstance(data, list) and data and all(isinstance(x, str) and x for x in data):
            samples_by_key[k] = data
    save(db, build_voice(plan, chosen or 0, samples_by_key))
    _retire_old_keys(db, styles, plan.old_cursors)
    return "done", plan

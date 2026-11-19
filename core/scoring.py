"""Выбор лучшего результата оценки вакансии по нескольким профилям."""
from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TypedDict, TypeVar

from core.scoring_v2 import all_remote_only, profile_country

ProfileT = TypeVar("ProfileT")
LOW_INFO_BADGE = '⚠️ мало данных'
_warned_empty_roles = set()


def default_queries(profiles):
    result, seen = [], set()
    for profile in profiles.values():
        for role in profile.target_roles:
            if role.casefold() not in seen:
                seen.add(role.casefold())
                result.append(role)
    return result


def apply_low_info_cap(scores: dict[str, dict], low_info: bool, cap: int) -> dict:
    result = {key: entry.copy() if isinstance(entry, dict) else entry for key, entry in scores.items()}
    for entry in result.values():
        if low_info and isinstance(entry, dict) and type(entry.get('score')) is int and entry['score'] > cap:
            entry.setdefault('raw_score', entry['score'])
            entry['score'] = cap
            reason = entry.get('reason') or ''
            entry['reason'] = (reason + '; ' if reason else '') + f'потолок {cap}: мало данных о вакансии'
    return result


def effective_roles(binding) -> list[int]:
    roles = list(dict.fromkeys(binding.professional_role))
    if not roles and binding.key not in _warned_empty_roles:
        _warned_empty_roles.add(binding.key)
        logging.getLogger(__name__).warning("Profile %s has no HH professional roles; not searched on HH", binding.key)
    return roles


def build_hh_search(hh_cfg, resumes, profiles, resolve_area=None):
    roles = (list(dict.fromkeys(role for b in resumes for role in effective_roles(b)))
             if resumes else list(hh_cfg.search.professional_role))
    active = list(profiles.values()) or [None]
    remote = all_remote_only(profiles)
    area = hh_cfg.search.area
    if remote:
        area = None
    elif resolve_area:
        ids = []
        for profile in active:
            country = profile_country(profile)
            if not country:
                break
            try:
                resolved = resolve_area(country) or []
                if not resolved:
                    break
                ids.extend(resolved)
            except Exception as exc:
                logging.getLogger(__name__).warning("HH area lookup failed for %r: %s", country, exc)
                break
        else:
            area = list(dict.fromkeys(ids))
    extra_params = {key: value for key, value in (hh_cfg.search.extra_params or {}).items()
                    if key != 'schedule'}
    return hh_cfg.search.model_copy(deep=True, update={"professional_role": roles, "area": area,
                                                       "schedule": "remote" if remote else None,
                                                       "extra_params": extra_params})


def threshold_for_key(hh_cfg, resumes, best_key):
    binding = next((b for b in resumes if best_key is not None and b.key == best_key), None)
    value = getattr(binding, "min_match_score", None)
    return value if type(value) is int else hh_cfg.min_match_score


def set_binding_field(resumes, key, field, value):
    if field not in {"professional_role", "min_match_score"}:
        raise ValueError("unsupported binding field")
    return [b.model_copy(update={field: value}, deep=True) if b.key == key else b for b in resumes]


def best_key_from_scores(scores: dict | None) -> str | None:
    # Некорректные оценки не участвуют в выборе профиля.
    if not isinstance(scores, dict):
        return None
    best_key = None
    best_score = None
    best_raw = None
    for key, entry in scores.items():
        score = entry.get("score") if isinstance(entry, dict) else None
        if type(score) is int:
            raw = entry.get('raw_score')
            raw = raw if type(raw) is int else score
            if best_score is None or score > best_score or (score == best_score and raw > best_raw):
                best_key, best_score, best_raw = key, score, raw
    return best_key


def ctx_profiles(ctx):
    return getattr(getattr(ctx, 'app', None), 'profiles', None)


def gate_profiles(ctx) -> dict:
    """Профили для keyword-гейтов: мульти-профиль или {'default': профиль} в single-режиме."""
    return app_gate_profiles(getattr(ctx, 'app', None))


def app_gate_profiles(app) -> dict:
    return getattr(app, 'profiles', None) or {'default': getattr(app, 'profile', None)}


def reason_line(reason) -> str:
    if not isinstance(reason, str):
        return ''
    reason = ' '.join(reason.split())
    if len(reason) > 160:
        reason = reason[:159].rstrip() + '…'
    return f'💬 {reason}' if reason else ''


def match_lines(scores, profiles=None, score=None, show_v2=False) -> list[str]:
    """Format the winning profile's score and short reason for a vacancy card.

    show_v2=True for vacancy cards that should show the v2 line: regular cards with the
    breakdown button, and deferred / no-reaction triage cards.
    """
    try:
        key = best_key_from_scores(scores)
        if key is not None and isinstance(key, str):
            entry = scores[key]
            label = ' '.join(key.split())
            if len(label) > 40:
                label = label[:39].rstrip() + '…'
            profile = profiles.get(key) if isinstance(profiles, Mapping) else None
            headline = getattr(profile, 'headline', None)
            if isinstance(headline, str):
                headline = ' '.join(headline.split())
                if len(headline) > 60:
                    headline = headline[:59].rstrip() + '…'
                if headline:
                    label += f' ({headline})'
            lines = [f"🎯 Мэтч: {entry['score']}% · {label}"]
            # Скоринг v2 считается в тени: строка есть только при готовом целочисленном балле.
            v2 = entry.get('v2')
            if show_v2 and isinstance(v2, dict) and type(v2.get('score')) is int:
                from core.scoring_v2_shadow import v2_warnings

                lines.append(f"🧪 v2: {v2['score']}%")
                lines.extend(v2_warnings(v2))
            reason = reason_line(entry.get('reason'))
            if reason:
                lines.append(reason)
            return lines
    except (TypeError, ValueError, KeyError, AttributeError):
        pass
    return [f'🎯 Мэтч: {score}%'] if type(score) is int else []


def profile_for_vacancy(ctx, vacancy, tag=''):
    '''Профиль-победитель по сохранённым оценкам вакансии (match_scores); дефолт при отсутствии/битье.'''
    try:
        raw = vacancy['match_scores'] if vacancy is not None else None
        scores = json.loads(raw or '{}')
    except (ValueError, TypeError, KeyError, IndexError):
        vid = vacancy['id'] if vacancy is not None else '?'
        ctx.log.warning('%s некорректные оценки профилей для %s', tag, vid)
        scores = {}
    return ctx.app.profile_for(best_key_from_scores(scores))


def _scores_of(ctx, vacancy, tag):
    '''Parse vacancy scores, warning on invalid data.'''
    try:
        raw = vacancy['match_scores'] if vacancy is not None else None
        scores = json.loads(raw or '{}')
    except (ValueError, TypeError, KeyError, IndexError):
        ctx.log.warning('%s некорректные оценки профилей вакансии', tag)
        return {}
    if not isinstance(scores, dict):
        ctx.log.warning('%s некорректные оценки профилей вакансии', tag)
        return {}
    return scores


def profile_choices_for_vacancy(ctx, vacancy, tag='') -> tuple[list[tuple[str, str]], str | None]:
    if not ctx.app.profiles:
        return [], None
    bindings = [b for b in ctx.app.cfg.resumes if b.key in ctx.app.profiles]
    if not bindings:
        return [], None
    scores = _scores_of(ctx, vacancy, tag)

    def score(binding):
        entry = scores.get(binding.key)
        value = entry.get('score') if isinstance(entry, dict) else None
        return value if type(value) is int else None

    by_key = {b.key: score(b) for b in bindings}
    ordered = sorted(bindings, key=lambda b: (by_key[b.key] is None, -(by_key[b.key] or 0)))
    options = [(b.key, f'{by_key[b.key]}% · {b.title}' if by_key[b.key] is not None
                else f'— · {b.title}') for b in ordered]
    best = best_key_from_scores(scores)
    if best not in {b.key for b in bindings}:
        best = bindings[0].key
    return options, best


def resolve_resume_ids(resumes, entries) -> dict[str, str]:
    result = {}
    for binding in resumes:
        title = binding.hh_title.strip()
        if title:
            matches = {resume_id for entry_title, resume_id in entries if entry_title.strip() == title}
            if len(matches) == 1:
                result[binding.key] = next(iter(matches))
    return result


def binding_for_key(ctx, key):
    return next((b for b in ctx.app.cfg.resumes if b.key == key), None) if key else None


def effective_cv_path(ctx, key) -> str:
    """Return the CV path for the profile selected by App.profile_for."""
    profiles = ctx.app.profiles
    if not profiles:
        return getattr(ctx.app.cfg, 'cv_path', '') or ''
    resumes = ctx.app.cfg.resumes
    eff_key = key if (key and key in profiles) else (resumes[0].key if resumes else None)
    binding = binding_for_key(ctx, eff_key)
    return getattr(binding, 'cv_path', '') if binding else ''


def resume_binding_for_key(ctx, key) -> tuple[str, str]:
    if not key:
        return '', ''
    binding = binding_for_key(ctx, key)
    if binding is None and ctx.app.cfg.resumes:
        ctx.log.warning('Не найдено резюме для профиля %s', key)
    if binding is None:
        return '', ''
    resolved = getattr(ctx, 'resume_ids', {}).get(key)
    return resolved or binding.hh_id, binding.hh_title


class Score(TypedDict):
    score: int
    reason: str


@dataclass
class ProfileScores:
    scores: dict[str, Score]
    best_key: str
    best_score: int
    best_reason: str


def score_profiles(score_fn: Callable[[str, ProfileT], tuple[int, str]],
                   text: str, profiles: dict[str, ProfileT]) -> ProfileScores:
    """При равенстве оценок выбирается первый профиль по порядку."""
    if not profiles:
        raise ValueError("profiles must not be empty")
    scores: dict[str, Score] = {}
    for key, profile in profiles.items():
        score, reason = score_fn(text, profile)
        scores[key] = {"score": score, "reason": reason}
    best_key = max(scores, key=lambda key: scores[key]["score"])
    best = scores[best_key]
    return ProfileScores(scores, best_key, best["score"], best["reason"])

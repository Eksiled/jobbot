"""Выбор лучшего результата оценки вакансии по нескольким профилям."""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypedDict, TypeVar

ProfileT = TypeVar("ProfileT")


def best_key_from_scores(scores: dict | None) -> str | None:
    # Некорректные оценки не участвуют в выборе профиля.
    if not isinstance(scores, dict):
        return None
    best_key = None
    best_score = None
    for key, entry in scores.items():
        score = entry.get("score") if isinstance(entry, dict) else None
        if type(score) is int and (best_score is None or score > best_score):
            best_key, best_score = key, score
    return best_key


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
    options = [(b.key, f'{b.title} — {by_key[b.key]}%' if by_key[b.key] is not None
                else f'{b.title} — скор —') for b in ordered]
    best = best_key_from_scores(scores)
    if best not in {b.key for b in bindings}:
        best = bindings[0].key
    return options, best


def resume_binding_for_key(ctx, key) -> tuple[str, str]:
    if not key:
        return '', ''
    binding = next((b for b in ctx.app.cfg.resumes if b.key == key), None)
    if binding is None and ctx.app.cfg.resumes:
        ctx.log.warning('Не найдено резюме для профиля %s', key)
    return (binding.hh_id, binding.hh_title) if binding else ('', '')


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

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


def resume_target_for_vacancy(ctx, vacancy, tag=''):
    '''(hh_id, hh_title) резюме профиля-победителя, ('', '') если нет биндинга/оценок.'''
    try:
        raw = vacancy['match_scores'] if vacancy is not None else None
        scores = json.loads(raw or '{}')
    except (ValueError, TypeError, KeyError, IndexError):
        ctx.log.warning('%s некорректные оценки профилей вакансии', tag)
        scores = {}
    best = best_key_from_scores(scores)
    binding = next((b for b in ctx.app.cfg.resumes if b.key == best), None)
    if binding is None and ctx.app.cfg.resumes:
        ctx.log.warning('%s не удалось определить целевое резюме по оценкам', tag)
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

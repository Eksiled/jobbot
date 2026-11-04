"""Выбор лучшего результата оценки вакансии по нескольким профилям."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TypedDict, TypeVar

ProfileT = TypeVar("ProfileT")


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

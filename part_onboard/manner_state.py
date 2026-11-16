"""Pure state transitions for the letter-manner questionnaire (#185, S3).

The step is derived, not stored: unanswered questions -> "question"; then samples until `need` -> "sample"; then "done".
"""
from __future__ import annotations

import re
import secrets

from core.letter_manner import QUESTIONS, Question

VERSION = 1
_OPTIONS = {q.id: {v for v, _ in q.options} for q in QUESTIONS}


def new_draft(profile_key: str, need: int) -> dict:
    return {"version": VERSION, "run": secrets.token_hex(4), "profile_key": profile_key, "need": need,
            "answers": {}, "samples": []}


def check_draft(value):
    """Return the draft if it is well-formed, else None (corrupt / other version)."""
    if not isinstance(value, dict) or value.get("version") != VERSION:
        return None
    answers, samples = value.get("answers"), value.get("samples")
    if (not isinstance(value.get("run"), str) or not re.fullmatch(r"[0-9a-f]{8}", value["run"])
            or not isinstance(value.get("profile_key"), str) or not value["profile_key"]
            or type(value.get("need")) is not int or value["need"] < 0
            or not isinstance(answers, dict) or not isinstance(samples, list)
            or any(not isinstance(s, str) for s in samples) or len(samples) > value["need"]):
        return None
    ids = [q.id for q in QUESTIONS]
    if list(answers) != ids[:len(answers)] or any(answers[k] not in _OPTIONS[k] for k in answers):
        return None
    if samples and len(answers) < len(ids):
        return None
    return value


def step(draft: dict) -> str:
    if len(draft["answers"]) < len(QUESTIONS):
        return "question"
    return "sample" if len(draft["samples"]) < draft["need"] else "done"


def current_question(draft: dict) -> Question | None:
    return QUESTIONS[len(draft["answers"])] if step(draft) == "question" else None


def answer(draft: dict, question_id: str, value: str) -> dict | None:
    """Record the answer to the CURRENT question; anything else (stale button, bad value) -> None."""
    question = current_question(draft)
    if question is None or question.id != question_id or value not in _OPTIONS[question_id]:
        return None
    return {**draft, "answers": {**draft["answers"], question_id: value}}


def accept_sample(draft: dict, text: str) -> dict:
    if step(draft) != "sample":
        return draft
    return {**draft, "samples": [*draft["samples"], text]}


def back(draft: dict) -> dict | None:
    """One step back: drop the last sample, else the last answer; nothing to undo -> None."""
    if draft["samples"]:
        return {**draft, "samples": draft["samples"][:-1]}
    if draft["answers"]:
        last = list(draft["answers"])[-1]
        return {**draft, "answers": {k: v for k, v in draft["answers"].items() if k != last}}
    return None

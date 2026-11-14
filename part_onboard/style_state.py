"""Pure state transitions for the letter-style questionnaire."""
from __future__ import annotations

import re
import secrets

from core.voice import ENGLISH, SLOT_ORDER, needs_english_sample, sample_plan

VERSION = 3


def new_draft(counts, languages, min_level):
    english = any(needs_english_sample(items, min_level=min_level) for items in languages)
    return {"version": VERSION, "run": secrets.token_hex(4), "plan": list(sample_plan(counts, with_english=english)),
            "samples": [], "attempts": 0, "gen": 0, "tone": None, "step": "sample"}


def check_draft(value):
    if not isinstance(value, dict) or value.get("version") != VERSION:
        return None
    plan, samples = value.get("plan"), value.get("samples")
    if (not isinstance(value.get("run"), str) or not re.fullmatch(r"[0-9a-f]{8}", value["run"])
            or not isinstance(plan, list) or any(x not in SLOT_ORDER for x in plan)
            or not isinstance(samples, list) or len(samples) > len(plan)
            or any(not isinstance(x, dict) or x.get("slot") != plan[i]
                   or not isinstance(x.get("text"), str) for i, x in enumerate(samples))
            or type(value.get("attempts")) is not int or value["attempts"] < 0
            or type(value.get("gen")) is not int or value["gen"] < 0
            or value.get("step") not in ("sample", "generate", "review", "remark")
            or (value.get("tone") is not None and not isinstance(value["tone"], dict))):
        return None
    if value["step"] == "sample" and len(samples) >= len(plan):
        return None
    if value["step"] != "sample" and len(samples) != len(plan):
        return None
    return value


def accept(draft, text):
    result = {**draft, "samples": [*draft["samples"],
                                   {"slot": draft["plan"][len(draft["samples"])], "text": text}]}
    if len(result["samples"]) == len(result["plan"]):
        result["step"] = "generate"
    return result


def review(draft, tone):
    return {**draft, "tone": tone, "step": "review", "gen": draft["gen"] + 1}


def retry(draft, max_attempts):
    attempts = draft["attempts"] + 1
    if attempts > max_attempts:
        return {**draft, "samples": [], "attempts": 0, "tone": None, "step": "sample"}
    return {**draft, "attempts": attempts, "step": "generate", "tone": None}


def trial_languages(draft, count):
    result = ["ru"] * count
    if ENGLISH in [sample["slot"] for sample in draft["samples"]]:
        result[-1] = "en"
    return result

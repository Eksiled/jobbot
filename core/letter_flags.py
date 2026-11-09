"""Pure heuristics for spotting formulaic cover-letter language."""

import re
from collections.abc import Iterable
from typing import NamedTuple


class Flag(NamedTuple):
    code: str
    label: str
    snippet: str


# Patterns describe phrases, not arbitrary substrings inside words.
METAPHOR_PATTERNS = (
    r"\bрвет(?:ся)?\s+процесс\w*\b", r"\bбол(?:ит|и)\s+(?:рекрутеров|бизнеса|команд\w*)\b",
    r"\bв\s+днк\b", r"\bгорю\s+(?:идеей|делом)\b", r"\bзажига\w*\b",
    r"\bна\s+стыке\b", r"\bточк\w*\s+роста\b", r"\bдрайвер\w*\s+(?:роста|изменений)\b",
    r"\bзакрыть\s+боль\b", r"\bживу\s+(?:продуктом|рекрутингом)\b",
    r"\bпрош(?:ел|ла|ли)\s+путь\s+(?:от|к)\b", r"\bin\s+my\s+dna\b",
    r"\bpassionate\s+about\b", r"\bat\s+the\s+intersection\s+of\b", r"\bpain\s+points\b",
    r"\bgame[- ]changer\b", r"\bmove\s+the\s+needle\b", r"\bwear\s+many\s+hats\b",
    r"\bthrive\s+in\b", r"\bfast-paced\b",
)

_RULES = (
    ("contrast", "противопоставление «не X, а Y»", (
        r"\bне\s+(?!только\b)[^,\n.!?]{1,80},\s*а\s+(?!(?:также|еще)\b)\w+", r"\bа\s+не\s+(?:просто|только)\b",
        r"\bnot\s+(?!only\b)(?:just\s+)?[^,\n.!?]{1,80},?\s+but\s+\w+",
    )),
    ("metaphor", "метафора-клише", METAPHOR_PATTERNS),
    ("company_pitch", "притянутая привязка к компании", (
        r"\bмне\s+близк(?:а|о|и)\b", r"\bразделяю\s+(?:ваши\s+)?ценности\b",
        r"\bваша\s+миссия\b", r"\bвпечатля(?:ет|ют)\s+ваш(?:а|е|и)?\b",
        r"\bдавно\s+слежу\s+за\b", r"\bвосхищ\w*\b", r"\bмечтаю\s+работать\b",
        r"\bi\s+admire\b", r"\byour\s+mission\b", r"\bi['’]ve\s+long\s+followed\b",
        r"\bshare\s+your\s+values\b", r"\bexcited\s+about\s+your\s+(?:company|mission|product)\b",
    )),
    ("template_open", "шаблонный зачин", (
        r"\bменя\s+зовут\b", r"\bс\s+большим\s+интересом\b",
        r"\bхочу\s+предложить\s+свою\s+кандидатуру\b", r"\bпрошу\s+рассмотреть\s+мою\s+кандидатуру\b",
        r"\bоткликаюсь\s+на\s+вакансию\b", r"\bувидел(?:а|\(а\))?\s+вашу\s+вакансию\b",
        r"\bi\s+am\s+writing\s+to\b", r"\bi['’]m\s+writing\s+to\s+express\b",
        r"\bi\s+am\s+excited\s+to\s+apply\b", r"\bi\s+would\s+like\s+to\s+apply\b",
        r"\bplease\s+consider\s+my\s+application\b",
    )),
    ("template_close", "шаблонный финал", (
        r"\bбуду\s+рад(?:а|\(а\))?\s+обсудить\b", r"\bс\s+нетерпением\s+жду\b",
        r"\bспасибо\s+за\s+(?:уделенное\s+)?внимание\b", r"\bспасибо\s+за\s+рассмотрение\b",
        r"\bнадеюсь\s+на\s+(?:обратную\s+связь|ответ)\b",
        r"\bготов(?:а|\(а\))?\s+ответить\s+на\s+(?:любые\s+)?вопросы\b",
        r"\blooking\s+forward\s+to\s+hearing\b", r"\bthank\s+you\s+for\s+your\s+consideration\b",
        r"\bi\s+look\s+forward\s+to\b", r"\bfeel\s+free\s+to\s+reach\s+out\b",
    )),
    ("motivation", "акцент на мотивации/соответствии", (
        r"\bидеально\s+подхожу\b", r"\bполностью\s+соответствую\b",
        r"\bсоответствую\s+(?:всем\s+)?требованиям\b",
        r"\bмой\s+опыт\s+(?:идеально|полностью)\s+(?:подходит|соответствует)\b",
        r"\bочень\s+мотивирован\w*\b", r"\bвысокая\s+мотивация\b", r"\bгорю\s+желанием\b",
        r"\bperfect\s+fit\b", r"\bideal\s+candidate\b", r"\bhighly\s+motivated\b",
        r"\bmeet\s+all\s+(?:the\s+)?requirements\b", r"\baligns\s+perfectly\b",
    )),
)

_SAMPLE_MARKERS = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    r"\bузбекистан\w*\b", r"\bазербайджан\w*\b", r"\bрестрикт\w*\b",
    r"\bмаркетолог\w*\b", r"\bсаппорт\w*\b", r"\bфилиал\b",
    r"\b10\s+человек\s+в\s+день\b", r"\bпулл\s+с\s+hh\b", r"\basap\b",
))


def _normalized(text: str) -> str:
    return text.replace("ё", "е").replace("Ё", "Е")


def _snippet(text: str) -> str:
    return " ".join(text.split())[:60]


def _remove_allowed(text: str, phrases: Iterable[str]) -> str:
    for phrase in phrases or ():
        if not phrase or not phrase.strip():
            continue
        pattern = r"(?<!\w)" + r"\s+".join(re.escape(_normalized(part)) for part in phrase.split()) + r"(?!\w)"
        # Mask, rather than join surrounding words or alter opening/closing offsets.
        matches = list(re.finditer(pattern, _normalized(text), re.IGNORECASE))
        for match in reversed(matches):
            start, end = match.span()
            text = text[:start] + re.sub(r"[^\n]", " ", text[start:end]) + text[end:]
    return text


def _mirror(text: str, vacancy: str, minimum: int) -> str:
    words = list(re.finditer(r"\w+", text))
    vacancy_words = [m.group().casefold() for m in re.finditer(r"\w+", vacancy)]
    minimum = max(1, minimum)
    runs = {tuple(vacancy_words[i:i + minimum]) for i in range(len(vacancy_words) - minimum + 1)}
    letter_words = [_normalized(m.group()).casefold() for m in words]
    for i in range(len(words) - minimum + 1):
        if tuple(letter_words[i:i + minimum]) in runs:
            return text[words[i].start():words[i + minimum - 1].end()]
    return ""


def detect_flags(text: str, vacancy_text: str = "", allowed_phrases: Iterable[str] = (),
                 mirror_min_words: int = 5, profile_text: str = "") -> list[Flag]:
    if not text:
        return []
    original = _remove_allowed(text, allowed_phrases)
    text = _normalized(original)
    result = []
    dash = re.search(r"[—–]", text, re.IGNORECASE)
    if dash:
        result.append(Flag("dash", "длинное тире", dash.group()))
    markdown = re.search(r"\*\*[^*\n]+\*\*|__[^_\n]+__|(?<![\w*])\*(?=\S)[^*\n]+?(?<=\S)\*(?![\w*])|`[^`\n]*`|`|\[[^\]\n]+\]\([^\s)]+\)|^\s*#[^\n]*", text, re.IGNORECASE | re.MULTILINE)
    bullets = list(re.finditer(r"^[ \t]*[-*•][ \t]+[^\n]+", text, re.IGNORECASE | re.MULTILINE))
    if markdown or len(bullets) >= 2:
        match = markdown or bullets[0]
        result.append(Flag("markdown", "markdown", _snippet(original[match.start():match.end()])))
    for code, label, patterns in _RULES:
        if code == "company_pitch" and vacancy_text:
            shared = _mirror(original, _normalized(vacancy_text), mirror_min_words)
            if shared:
                result.append(Flag("mirror", "зеркалит текст вакансии", _snippet(shared)))
        section = text[:200] if code == "template_open" else text[-250:] if code == "template_close" else text
        matches = (re.search(_normalized(p), section, re.IGNORECASE) for p in patterns)
        match = min((m for m in matches if m), key=lambda m: m.start(), default=None)
        if match:
            offset = len(text) - len(section) if code == "template_close" else 0
            result.append(Flag(code, label, _snippet(original[offset + match.start():offset + match.end()])))
    sources = _normalized((vacancy_text or "") + "\n" + (profile_text or ""))
    leaks = [match for pattern in _SAMPLE_MARKERS if not pattern.search(sources)
             for match in pattern.finditer(text)]
    if leaks:
        match = min(leaks, key=lambda m: m.start())
        result.append(Flag("sample_leak", "деталь из образца голоса",
                           original[match.start():match.end()]))
    return result


def flag_lines(flags) -> list[str]:
    return [f"нейро: {flag.label} («{flag.snippet}»)" for flag in flags or ()]


def warning_lines(text, vacancy_text="", allowed_phrases=()) -> list[str]:
    return flag_lines(detect_flags(text, vacancy_text, allowed_phrases))


def display_warnings(warnings) -> list[str]:
    ordered = sorted(warnings, key=lambda line: line.startswith(("стиль:", "нейро:")))
    return ordered[:10] + ([f"… и ещё {len(ordered) - 10}"] if len(ordered) > 10 else [])


def flags_instruction(flags) -> str:
    flags = list(flags or ())
    items = [f"{flag.label} («{flag.snippet}»)" for flag in flags or ()]
    if not items:
        return ""
    instruction = ("Перепиши письмо, убрав: " + "; ".join(items)
                   + ". Сохрани факты, язык письма и длину; не добавляй новых фактов.")
    if any(flag.code == "sample_leak" for flag in flags):
        instruction += " Убери детали из образцов голоса (они не относятся к кандидату)."
    return instruction

"""Extract and classify requested cover-letter phrases without side effects."""

import re
from typing import NamedTuple

from core.text_norm import normalize_typography

MAX_CHARS = 80
MAX_WORDS = 12


class CodePhrase(NamedTuple):
    phrase: str
    safe: bool
    reason: str


_RU_VERB = re.compile(r"\b(?:напишите|укажите|добавьте|начните|вставьте|упомяните|ответьте)\b", re.I)
_RU_REF = re.compile(r"\b(?:сопроводительн\w*|письм\w*|отклик\w*)\b", re.I)
_EN_VERB = re.compile(r"\b(?:include|mention|write|add|start\s+(?:your\s+)?(?:cover\s+letter|application)\s+with)\b", re.I)
_EN_REF = re.compile(r"\b(?:cover\s+letter|application)\b", re.I)
_COVER_REF = re.compile(r"\b(?:сопроводительн\w*|cover\s+letter)\b", re.I)
_QUOTED = re.compile(r'«([^»]*)»|"([^"]*)"|“([^”]*)”|(?<!\w)\'([^\']*)\'(?!\w)')
_URL = re.compile(r"(?:\bhttps?\b|\bwww\.|(?<![@\w.-])[\w-]+\.(?:ru|com|io|org|net|me)\b)", re.I)
_CONTACT = re.compile(r"(?:[\w.+%-]+@[\w.-]+|@\w+)", re.I)
_PHONE = re.compile(r"(?<!\w)\+?\d[\d ()+-]*\d(?!\w)")
_GREETING = re.compile(r"^\s*(?:здравствуйте|добрый\s+день|добрый\s+вечер|привет|hello|hi|dear)\b", re.I)


def _reason(phrase: str) -> str:
    if _URL.search(phrase):
        return "ссылка"
    if _CONTACT.search(phrase):
        return "контакт"
    if any(sum(ch.isdigit() for ch in m.group()) >= 7 for m in _PHONE.finditer(phrase)):
        return "телефон"
    if len(phrase) > MAX_CHARS or len(phrase.split()) > MAX_WORDS:
        return "длинная"
    if "\n" in phrase or "\r" in phrase:
        return "многострочная"
    return ""


def find_code_phrases(vacancy_text: str) -> list[CodePhrase]:
    found: list[CodePhrase] = []
    seen: dict[str, int] = {}
    # Keep offsets unchanged so extraction retains the original spelling.
    normalized = vacancy_text.replace("ё", "е").replace("Ё", "Е")
    offset = 0
    for line in normalized.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        # A sentence ends at punctuation followed by whitespace or the line end;
        # dots inside domains and email addresses must stay intact.
        masked = _QUOTED.sub(
            lambda match: re.sub(r"[.!?]", " ", match.group()), content
        )
        for sentence_match in re.finditer(r"[^\n]*?(?:[.!?](?=\s|$)|$)", masked):
            sentence = content[sentence_match.start():sentence_match.end()]
            if not sentence:
                continue
            triggers = []
            for verbs, refs, russian in ((_RU_VERB, _RU_REF, True), (_EN_VERB, _EN_REF, False)):
                references = list(refs.finditer(sentence))
                for verb in verbs.finditer(sentence):
                    qualifying_refs = [
                        ref for ref in references
                        if ref.start() >= verb.end()
                        or (not russian and verb.start() <= ref.start() < verb.end())
                        or (not russian and ref.end() <= verb.start()
                            and _COVER_REF.fullmatch(ref.group()))
                        or (russian and ref.end() <= verb.start())
                    ]
                    if qualifying_refs:
                        triggers.append((verb, any(_COVER_REF.fullmatch(ref.group()) for ref in qualifying_refs)))
            for trigger, cover_ref in sorted(triggers, key=lambda item: item[0].start()):
                start = offset + sentence_match.start() + trigger.end()
                end = offset + sentence_match.end()
                original_tail = vacancy_text[start:end]
                quoted = list(_QUOTED.finditer(original_tail))
                if not quoted:
                    # An opened quote may continue across lines; retain it so safety
                    # classification can reject the complete multiline phrase.
                    opening = re.search(r'''[«"“']''', original_tail)
                    if opening:
                        quote_start = start + opening.start()
                        extended = _QUOTED.match(vacancy_text, quote_start)
                        if extended and ("\n" in extended.group() or "\r" in extended.group()):
                            quoted = [extended]
                if quoted:
                    # A dash introducing a separate clause must not turn a later
                    # incidental quotation into a requested phrase.
                    eligible = []
                    for match in quoted:
                        quote_start = match.start() - (start if match.string is vacancy_text else 0)
                        prefix = original_tail[:quote_start]
                        dashes = re.finditer(r"\s[-—–]\s", prefix)
                        if not any(prefix[dash.end():].strip() for dash in dashes):
                            eligible.append(match)
                    quoted = eligible
                    phrases = [next(group for group in match.groups() if group is not None).strip()
                               for match in quoted]
                else:
                    delimiter = re.search(r":", original_tail)
                    if not delimiter:
                        continue
                    phrases = [original_tail[delimiter.end():].strip().rstrip(".,!?;:").strip()]
                for phrase in phrases:
                    if not phrase:
                        continue
                    reason = _reason(phrase)
                    if reason and not cover_ref:
                        continue
                    if not reason and not quoted:
                        reason = "без кавычек"
                    item = CodePhrase(phrase, not reason, reason)
                    key = phrase.casefold()
                    if key in seen:
                        index = seen[key]
                        if item.safe and not found[index].safe:
                            found[index] = item
                    else:
                        seen[key] = len(found)
                        found.append(item)
        offset += len(line)
    return found


def _normalize(text: str) -> str:
    return " ".join(text.casefold().replace("ё", "е").split())


def has_phrase(letter: str, phrase: str) -> bool:
    for text, candidate in ((letter, phrase), (normalize_typography(letter), normalize_typography(phrase))):
        needle = _normalize(candidate).strip('«»"“”')
        if needle and re.search(r"(?<!\w)" + re.escape(needle) + r"(?!\w)", _normalize(text)):
            return True
    return False


def safe_phrases(vacancy_text: str) -> list[str]:
    return [item.phrase for item in find_code_phrases(vacancy_text) if item.safe]


def confirm_lines(letter: str, vacancy_text: str) -> tuple[list[str], list[str]]:
    keys, warnings = [], []
    for item in find_code_phrases(vacancy_text):
        if item.safe and has_phrase(letter, item.phrase):
            keys.append(f"🔑 Кодовая фраза работодателя: «{item.phrase}» — вставлена дословно")
        else:
            phrase = item.phrase if len(item.phrase) <= MAX_CHARS else item.phrase[:MAX_CHARS] + "…"
            reason = "нет в письме" if item.safe else item.reason
            if reason == "без кавычек":
                warnings.append(f"возможна кодовая фраза (без кавычек): «{phrase}» — проверь и впиши вручную, если нужно")
            else:
                warnings.append(f"кодовая фраза не вставлена ({reason}): «{phrase}» — впиши вручную, если нужно")
    return keys, warnings


def phrase_keys(letter: str, vacancy_text: str) -> str:
    keys, _ = confirm_lines(letter, vacancy_text)
    return "\n".join(keys) + "\n\n" if keys else ""


def insert_phrase(letter: str, phrase: str) -> str:
    if not phrase or has_phrase(letter, phrase):
        return letter
    first, separator, rest = letter.partition("\n")
    if _GREETING.match(first.replace("ё", "е").replace("Ё", "Е")):
        if not separator:
            return first + "\n" + phrase
        if rest.startswith("\n"):
            return first + "\n\n" + phrase + "\n" + rest
        return first + "\n" + phrase + "\n" + rest
    return phrase + ("\n" + letter if letter else "")

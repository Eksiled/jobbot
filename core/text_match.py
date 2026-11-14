"""Pure keyword matching helpers."""
import re
from bisect import bisect_right
from functools import lru_cache

TG_SERVICE_PATHS: frozenset[str] = frozenset({
    'joinchat', 's', 'share', 'addstickers', 'addemoji', 'proxy', 'socks', 'iv',
    'c', 'bg', 'setlanguage', 'addlist', 'list', 'boost', 'm',
})


def kw_pattern(kw: str) -> re.Pattern[str]:
    r"""Ключевое слово как префикс слова: \bрекрут\w* ловит рекрутер/рекрутинг,
    \bhr\w* ловит HR/HRBP/HRD, но НЕ 'through'/'hryvnia' (нет границы слова перед
    'hr'). В фразах суффикс допускается у последнего слова и у нефинальных
    кириллических слов для склонений. Английские нефинальные слова (ta, of)
    совпадают точно: например, 'ta manager' не ловит 'task manager'."""
    tokens = kw.split()
    parts = []
    for i, token in enumerate(tokens):
        is_last = i == len(tokens) - 1
        suffix = r"\w*" if is_last or re.search(r"[а-яё]", token, re.IGNORECASE) else ""
        parts.append(re.escape(token) + suffix)
    pattern = r"\b" + r"\s+".join(parts)
    return re.compile(pattern, re.IGNORECASE | re.UNICODE)


def _kw_hit(text: str, kw: str) -> bool:
    return kw_pattern(kw).search(text) is not None




# --- #158: forbidden words (role_exclude, stop words) with negation ---------------
# Clause = part of a sentence: punctuation, brackets, bullets, line breaks and a
# spaced dash end it. A marker in a neighbouring clause never negates a match.
_CLAUSE_BREAK = re.compile(r"[.!?;,\n\r()\[\]{}•|]|\s[-–—]\s")
_WORD = re.compile(r"\w+")


@lru_cache(maxsize=512)
def _phrase_pattern(phrase: str) -> re.Pattern[str]:
    """Marker/exception phrase as whole words (no suffix): 'не' never matches 'нет'."""
    body = r"\s+".join(re.escape(token) for token in phrase.split())
    return re.compile(r"(?<!\w)" + body + r"(?!\w)", re.IGNORECASE | re.UNICODE)


@lru_cache(maxsize=512)
def forbidden_pattern(word: str) -> re.Pattern[str]:
    r"""kw_pattern semantics (word start + case suffix, class A); a word that starts
    with a non-word char (hashtag '#cv') gets a (?<!\w) left boundary instead of \b."""
    pattern = kw_pattern(word.strip())
    if _WORD.match(word.strip()):
        return pattern
    return re.compile(r"(?<!\w)" + pattern.pattern.removeprefix(r"\b"), pattern.flags)


def _blank(text: str, phrases) -> str:
    """Replace exception phrases with spaces of the same length (offsets stay valid)."""
    for phrase in phrases or ():
        if phrase and phrase.strip():
            text = _phrase_pattern(phrase).sub(lambda m: " " * len(m.group(0)), text)
    return text


def _clause_breaks(text: str) -> tuple[list[int], list[int]]:
    """Clause break (start, end) offsets of text — computed once per text."""
    starts, ends = [], []
    for brk in _CLAUSE_BREAK.finditer(text):
        starts.append(brk.start())
        ends.append(brk.end())
    return starts, ends


def match_negated(text: str, start: int, end: int, rules, breaks=None) -> bool:
    """Is text[start:end] (a forbidden-word match) under negation?

    `rules` — negation rules from config (`TgFilterCfg.negation`): `before` markers
    («без», «no», «without») may stand at most `before_gap_words` words before the
    match, `after` markers («не нужен», «not required») at most `after_gap_words`
    (0 for a multi-word match — a phrase is the whole noun group, decision «Да»)
    words after it; both only inside the match's clause. `exceptions` («не только»,
    «без опыта») are removed first — they look like negation but are not.
    `breaks` — precomputed `_clause_breaks(text)` (forbidden_hit passes it once per text)."""
    starts, ends = breaks if breaks is not None else _clause_breaks(text)
    i = bisect_right(ends, start)          # breaks that end at or before the match
    left = ends[i - 1] if i else 0
    j = bisect_right(starts, end - 1)      # first break that starts at or after the match end
    right = starts[j] if j < len(starts) else len(text)
    before = _blank(text[left:start], rules.exceptions)
    after = _blank(text[end:right], rules.exceptions)
    # A multi-word match (phrase) is already the whole noun group: no words after it.
    after_gap = 0 if re.search(r"\s", text[start:end]) else rules.after_gap_words
    for marker in rules.before or ():
        if not marker or not marker.strip():
            continue
        hits = list(_phrase_pattern(marker).finditer(before))
        if hits and len(_WORD.findall(before[hits[-1].end():])) <= rules.before_gap_words:
            return True
    for marker in rules.after or ():
        if not marker or not marker.strip():
            continue
        hit = _phrase_pattern(marker).search(after)
        if hit and len(_WORD.findall(after[:hit.start()])) <= after_gap:
            return True
    return False


def forbidden_hit(text: str, word: str, rules) -> bool:
    """A forbidden word counts only where it is NOT under negation:
    «без массового подбора» is not a hit for 'массов', «массовый подбор» is."""
    if not word or not word.strip() or not text:
        return False
    breaks = None
    for m in forbidden_pattern(word).finditer(text):
        if breaks is None:
            breaks = _clause_breaks(text)
        if not match_negated(text, m.start(), m.end(), rules, breaks):
            return True
    return False


def first_forbidden(text: str, words, rules) -> str | None:
    """The first word of `words` with a non-negated hit in `text`, else None.
    The single matcher for every forbidden-word list (role_exclude, stop words)."""
    return next((word for word in words or () if forbidden_hit(text, word, rules)), None)

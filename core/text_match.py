"""Pure keyword matching helpers."""
import re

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



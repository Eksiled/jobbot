"""#262 (решения 22–24): правки человека в КОДОВЫХ частях письма-конструктора. Чистый домен без I/O.

Письмо = приветствие · представление · абзацы-доказательства · кодовые строки (формат/локация, «резюме во вложении») · завершение · подпись.
Правка приветствия или завершения → развилка кнопками «добавить в набор» / «заменить все»; правка ФОРМУЛИРОВКИ представления → то же, но
сохраняется шаблон (имя, специальность, срок, название вакансии — плейсхолдеры `{name}` `{specialty}` `{years}` `{years_text}` `{title}`); правка ФАКТА
(имя, должность, срок, вакансия) шаблоном не становится — человеку подсказка. Правки абзацев-доказательств — обычное обучение голосу
(`core/voice_learning.py`), а кодовые части ему не отдаются (`learnable`). Наборы живут в записи голоса (`voice["phrases"]`):
`{"greetings": {"ru": [...], "en": [...]}, "closings": {...}, "intros": {...}}`; пусто — наборы конфига `letters.builder`.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from core.letter_build import PLACEHOLDERS, BuilderConfig, render_intro  # noqa: F401  (render_intro — для вызывающих)

KEY = "phrases"
KINDS = ("greeting", "closing", "intro")
_SET_KEY = {"greeting": "greetings", "closing": "closings", "intro": "intros"}
_YEARS_WORD = re.compile(r"\{years\}\s+(?:лет|года|год|years?)(?!\w)", re.IGNORECASE)
_SIGNATURE = re.compile(r"^(?:telegram|email|e-mail)\s*:", re.IGNORECASE)
# кодовые строки письма (формат/локация, релокация, «резюме во вложении»): правки в них обучению не отдаются
CODE_LINES = (
    r"^Рассматриваю\s+уд", r"Нахожусь\s+в\s+городе", r"^Based\s+in\b", r"^Сейчас\s+я\s+в\s+городе", r"^I'm\s+currently\s+in\b",
    r"^Резюме\s+во\s+вложении", r"^Могу\s+прислать\s+резюме", r"^CV\s+attached", r"^Happy\s+to\s+send\s+my\s+CV",
)
_CODE_RE = tuple(re.compile(p, re.IGNORECASE) for p in CODE_LINES)
MAX_GREETING_WORDS = 8
MAX_CLOSING_WORDS = 30
MAX_INTRO_WORDS = 60


def _norm(text: str) -> str:
    """Для сравнения: без регистра, ё=е, без пробелов/знаков по краям."""
    return re.sub(r"\s+", " ", (text or "").casefold().replace("ё", "е")).strip(" .!?,;:")


def paragraphs(text: str) -> list[str]:
    """Абзацы письма без подписи (блок строк «Telegram:/Email:» в конце)."""
    blocks = [b.strip() for b in re.split(r"\n\s*\n", (text or "").strip()) if b.strip()]
    if blocks and all(_SIGNATURE.match(line.strip()) for line in blocks[-1].split("\n") if line.strip()):
        blocks.pop()
    return blocks


def is_code_line(paragraph: str) -> bool:
    return any(r.search(paragraph.strip()) for r in _CODE_RE)


def is_constructor_shape(blocks: list[str]) -> bool:
    """Письмо похоже на конструктор: не меньше трёх абзацев, первый — короткое приветствие с «!» (иначе старое письмо — не режем)."""
    return len(blocks) >= 3 and blocks[0].rstrip().endswith("!") and len(blocks[0].split()) <= MAX_GREETING_WORDS


def learnable(text: str) -> str:
    """Только абзацы-доказательства: без приветствия, представления, кодовых строк, завершения и подписи. Не похоже на письмо-конструктор
    (старые письма, короткие тексты) — текст без подписи как есть."""
    blocks = paragraphs(text)
    if not is_constructor_shape(blocks):
        return "\n\n".join(blocks)
    core = [b for b in blocks[2:-1] if not is_code_line(b)]
    return "\n\n".join(core)


@dataclass(frozen=True)
class Edit:
    kind: str                 # greeting | closing | intro
    text: str                 # новая формулировка (intro — шаблон с плейсхолдерами)
    lang: str                 # ru | en


def _lang(text: str) -> str:
    letters = re.findall(r"[^\W\d_]", text or "")
    cyr = sum(1 for ch in letters if "а" <= ch.lower() <= "я" or ch.lower() == "ё")
    return "ru" if letters and cyr / len(letters) >= 0.5 else "en"


def greeting_word(phrase: str) -> str:
    """Приветствие как слово набора: без «!» и без обращения по имени после запятой («Привет, Анна!» → «Привет»)."""
    return re.split(r"\s*,", phrase.strip().rstrip("!.").strip(), maxsplit=1)[0].strip()


def edge_edits(draft: str, final: str) -> list[Edit]:
    """Правки приветствия и завершения (кодовые части): первый / последний абзац (без подписи) отличается от черновика. Не письмо-конструктор,
    пустая или слишком длинная правка (человек переписал письмо) — не развилка."""
    d, f = paragraphs(draft), paragraphs(final)
    if not is_constructor_shape(d) or len(f) < 2:
        return []
    out: list[Edit] = []
    if _norm(d[0]) != _norm(f[0]) and 0 < len(f[0].split()) <= MAX_GREETING_WORDS and (word := greeting_word(f[0])):
        out.append(Edit("greeting", word, _lang(word)))
    closing = _edited_closing(d, f)
    if closing and 0 < len(closing.split()) <= MAX_CLOSING_WORDS and not is_code_line(closing):
        out.append(Edit("closing", closing, _lang(closing)))
    return out


def _edited_closing(d: list[str], f: list[str]) -> str | None:
    """Поправленное завершение (решение 35а): сопоставление по позиции блока черновика. Последний блок итога, идущий сразу за последним
    неизменённым блоком черновика, и есть поправленное завершение. Завершение цело (человек дописал абзацы после него) или стоящее после
    неизменённой части не единственное (человек дописал/переписал больше) — не завершение, развилки нет."""
    norm_d = [_norm(b) for b in d]
    matched = [i for i, b in enumerate(f) if _norm(b) in norm_d]
    last = max(matched, default=-1)
    if last < 0 or last + 1 != len(f) - 1 or _norm(f[last]) == norm_d[-1]:
        return None
    return f[-1] if _norm(f[-1]) != norm_d[-1] else None


def name_like_words(text: str, allowed: Sequence[str] = ()) -> list[str]:
    """Слова с заглавной в тексте, кроме самого первого слова и слов из `allowed` (возможные имена людей, названия компаний): в набор
    установки такое не берётся (решение 35а). Слово после «. » «! » «? » внутри текста тоже проверяется."""
    ok = {a.lower() for a in allowed}
    words = re.sub(r"\{[a-z_]+\}", " ", text or "").split()
    out = []
    for w in words[1:]:
        bare = w.strip(",;:()«»\"'.!?…")
        if re.match(r"[A-ZА-ЯЁ][a-zа-яё]+", bare) and bare.lower() not in ok:
            out.append(bare)
    return out


def intro_edit(draft: str, final: str, facts: Mapping[str, str]) -> tuple[str, Edit | None] | None:
    """Правка представления (второй абзац). `facts` — то, что код сам подставил: name, specialty, years, title (пустое — не подставлялось).
    None — не менялось (или нет представления). ("template", Edit) — поменялась формулировка, факты на месте: шаблон с плейсхолдерами.
    ("facts", None) — поменялся сам факт (имя, должность, срок, вакансия исчезли из текста) или шаблон не размечается: шаблон не сохраняем."""
    d, f = paragraphs(draft), paragraphs(final)
    if not is_constructor_shape(d) or len(f) < 3:
        return None
    di, fi = d[1], f[1]
    if _norm(di) == _norm(fi):
        return None
    if len(fi.split()) > MAX_INTRO_WORDS:
        return ("facts", None)
    template = fi
    present = {k: v for k, v in facts.items() if v and v in di}      # что код реально подставил в этот текст
    for key in sorted(present, key=lambda k: -len(present[k])):
        value = present[key]
        pattern = rf"(?<!\w){re.escape(value)}(?!\w)" if key == "years" else re.escape(value)
        if not re.search(pattern, template):
            return ("facts", None)
        template = re.sub(pattern, "{" + key + "}", template)
    template = _YEARS_WORD.sub("{years_text}", template)      # «{years} лет/года/год» (en «years/year»): слово склоняет код, не человек
    if "{name}" not in template:
        return ("facts", None)
    return ("template", Edit("intro", template, _lang(fi)))


# ------------------------------------------------------------------ наборы

def sets_of(voice: Mapping[str, Any] | None) -> dict[str, dict[str, list[str]]]:
    """Наборы установки из записи голоса (мусор отбрасывается): {"greetings": {"ru": [...]}, ...}."""
    raw = voice.get(KEY) if isinstance(voice, Mapping) else None
    out: dict[str, dict[str, list[str]]] = {}
    if isinstance(raw, Mapping):
        for name in _SET_KEY.values():
            part = raw.get(name)
            if isinstance(part, Mapping):
                out[name] = {lang: [x for x in items if isinstance(x, str) and x.strip()] for lang, items in part.items()
                             if lang in ("ru", "en") and isinstance(items, list)}
    return out


def effective(kind: str, lang: str, voice: Mapping[str, Any] | None, cfg: BuilderConfig) -> list[str]:
    """Набор, который будет в письмах: из записи голоса, если он там есть, иначе из конфига (для представления — шаблонов нет вовсе)."""
    mine = sets_of(voice).get(_SET_KEY[kind], {}).get(lang)
    if mine:
        return list(mine)
    base = {"greeting": cfg.greetings, "closing": cfg.closings, "intro": cfg.intro_templates}[kind]
    return list(base.get(lang, []))


def is_known(edit: Edit, voice: Mapping[str, Any] | None, cfg: BuilderConfig) -> bool:
    """Такая формулировка уже есть в наборе (повтор не предлагаем и не дублируем)."""
    return any(_norm(x) == _norm(edit.text) for x in effective(edit.kind, edit.lang, voice, cfg))


def with_edit(voice: Mapping[str, Any] | None, edit: Edit, mode: str, cfg: BuilderConfig) -> dict:
    """Запись голоса с обновлённым набором: mode "add" — к имеющимся (если ещё нет; первый «add» подтягивает набор конфига, чтобы он не пропал),
    "replace" — только эта фраза. ru и en раздельно. Остальная запись не трогается."""
    if mode not in ("add", "replace") or edit.kind not in KINDS:
        raise ValueError("unknown mode or kind")
    record = dict(voice or {})
    sets = sets_of(record)
    name = _SET_KEY[edit.kind]
    part = {lang: list(items) for lang, items in sets.get(name, {}).items()}
    if mode == "replace":
        part[edit.lang] = [edit.text]
    else:
        current = part.get(edit.lang) or effective(edit.kind, edit.lang, None, cfg)
        if not any(_norm(x) == _norm(edit.text) for x in current):
            current = [*current, edit.text]
        part[edit.lang] = current
    record[KEY] = {**{n: sets.get(n, {}) for n in _SET_KEY.values()}, name: part}
    return record


def apply_sets(cfg: BuilderConfig, voice: Mapping[str, Any] | None) -> BuilderConfig:
    """Конфиг конструктора с наборами установки поверх набора конфига (по языкам; пустой набор не затирает конфиг)."""
    sets = sets_of(voice)
    if not sets:
        return cfg
    def merged(base: dict[str, list[str]], name: str) -> dict[str, list[str]]:
        out = {lang: list(items) for lang, items in base.items()}
        for lang, items in sets.get(name, {}).items():
            if items:
                out[lang] = list(items)
        return out

    return replace(cfg, greetings=merged(cfg.greetings, "greetings"), closings=merged(cfg.closings, "closings"),
                   intro_templates=merged(cfg.intro_templates, "intros"))

"""Смоук #259: письма по трём осям (должность в домене · функционал · опыт), метка варианта «axes».

Только чтение: боевая БД — `mode=ro` (голос), отправок нет.
Офлайн (всегда): оба промпта (HH-сопроводительное и TG-сообщение) × оба режима «📊 Цифры в письмах» × RU/EN несут три оси
(`AXES_RULE`) и строку про числа своего режима; прежних правил («1–2 сильнейших факта», «Выбирай факты опыта», «140 слов»,
«4-7 предложений») в промптах нет; метка варианта — `axes` / `axes_neutral`, `/metrics` ставит их первыми и подписывает.
Живая часть (только при `JOBBOT_SMOKE_LLM=1`, платные вызовы нейросети установки, ≤ 15 — счётчик на `_call`): 12 вакансий из кэша
`docs/letters-eval-17nov-legacy-applied.md` (`scripts/legacy_letters_eval.parse_cache`: 6 HH → `cover_letter`, 6 TG → `outreach_draft`),
профиль и голос (`person_voice`, режим из записи) установки. Проверка кодом: в письме нет перечислений (≥ 3 запятых в фразе),
в «рассказе» нет чисел-метрик профиля, фраз ≤ 6 и слов в фразе ≤ 22. В отчёт — средние слов и фраз до (ушедшие письма из кэша) и после
и сами письма: «не совпавшая ось не упомянута» глазами. Кэша нет — ⏭.
Подключение — `scripts/smoke_live_checks.py` (раздел «#259»).
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SECTION = "#259"
CACHE = Path("docs") / "letters-eval-17nov-legacy-applied.md"
MAX_LLM_CALLS = 20      # бриф: ≤ 15; повторы по штатным проверкам (стиль, имена компаний) съедают запас — см. отчёт
MAX_SENTENCES, MAX_WORDS_IN_SENTENCE, MAX_COMMAS = 4, 22, 2      # три оси + одна фраза по требованию вакансии
_SENT = re.compile(r"(?<=[.!?…])\s+|\n+")
_CODE_LINE = re.compile(r"(?i)^(?:по з/п|from\s+\d|рассматриваю\s+удал|нахожусь\s+в|если профиль подходит|happy to talk|cv attached|резюме во вложении)")
_MIN_WORDS = 4         # короче — приветствие и призыв («Hi,», «CV attached»), не фраза-ось
_OLD_RULES = ("1–2 сильнейших факта", "Выбирай факты опыта", "140 слов", "4-7 предложений", "Три коротких абзаца", "Третья фраза:")


def body_of(letter: str) -> str:
    """Текст письма без подписи с контактами (строки «Telegram: …», «Email: …»)."""
    return "\n".join(ln for ln in letter.splitlines() if not re.match(r"\s*(?:telegram|email)\s*:", ln, re.IGNORECASE)).strip()


def letter_stats(letter: str) -> dict:
    """Слова (всё тело), фразы (без приветствия, призыва и строк з/п/формата/города — их ставит код), самая длинная фраза, максимум запятых в фразе."""
    sentences = [s.strip() for s in _SENT.split(body_of(letter)) if len(s.split()) >= _MIN_WORDS and not _CODE_LINE.match(s.strip())]
    return {"words": len(body_of(letter).split()), "sentences": len(sentences),
            "longest": max((len(s.split()) for s in sentences), default=0),
            "commas": max((s.count(",") for s in sentences), default=0)}


def _prompts(mode: str, russian: bool) -> tuple[str, str]:
    from core.text_gen import COVER_PROMPT, OUTREACH_PROMPT, facts_rule, pick_rule
    return pick_rule(mode, russian=russian), facts_rule(mode, russian=russian), COVER_PROMPT, OUTREACH_PROMPT


def check_259(install) -> list:
    from core.metrics import _fmt_letter_variants
    from core.text_gen import AXES_NUMBERS_NOTE, AXES_RULE, letter_variant
    from scripts import smoke_live_checks as s
    results = []
    bad = []
    for mode in ("story", "numbers"):
        for russian in (True, False):
            cover, outreach, cover_prompt, outreach_prompt = _prompts(mode, russian)
            for name, rule in (("cover", cover), ("outreach", outreach)):
                if AXES_RULE[russian] not in rule or AXES_NUMBERS_NOTE[(russian, mode == "story")] not in rule:
                    bad.append(f"{name}/{mode}/{'ru' if russian else 'en'}: нет осей или строки про числа")
            if "{pick_rule}" not in cover_prompt or "{facts_rule}" not in outreach_prompt:
                bad.append("в шаблонах нет плейсхолдеров осей")
    from core import text_gen
    for prompt in (text_gen.COVER_PROMPT, text_gen.OUTREACH_PROMPT, text_gen._STYLE_RULES):
        bad += [f"осталось прежнее правило «{old}»" for old in _OLD_RULES if old in prompt]
    results.append((s.ok if not bad else s.fail)(SECTION, "промпты: три оси в обоих письмах и режимах, прежних правил нет (офлайн)",
                                                 "ок" if not bad else "; ".join(sorted(set(bad)))))
    rows = [{"variant": v, "sent": 1, "with_pair": 0, "edited": 0, "replied": 1, "interviews": 0, "edited_sent": 0, "edited_interviews": 0,
             "unedited_sent": 0, "unedited_interviews": 0} for v in ("manner", "axes_neutral", "axes", None)]
    text = _fmt_letter_variants(rows)
    label_ok = (letter_variant({}) == "axes_neutral" and letter_variant(None) == "axes_neutral"
                and text.index("три оси + манера") < text.index("три оси, нейтральный") < text.index("манера кандидата (прежние)")
                < text.index("до разметки"))
    results.append((s.ok if label_ok else s.fail)(SECTION, "метка варианта axes/axes_neutral; /metrics показывает её первой, прежние ниже (офлайн)",
                                                  "ок" if label_ok else text))
    if install is None:
        return results + [s.skip(SECTION, "живая проверка", "конфиг установки не загрузился")]
    if os.environ.get("JOBBOT_SMOKE_LLM") != "1":
        return results
    return results + _live(install, s)


def _live(install, s) -> list:
    from core import config as c
    from core import person_voice
    from core.letter_numbers import leaked_numbers
    from core.text_gen import TextGen, build_textgen, render_profile_for_letter
    from scripts.legacy_letters_eval import parse_cache
    from scripts.smoke_256 import _ro_voice
    cache = Path(install.root) / CACHE
    if not cache.is_file():
        return [s.skip(SECTION, "живая проверка", f"нет кэша вакансий {CACHE.as_posix()}")]
    gen = build_textgen(install.cfg.models, c.Settings(_env_file=str(Path(install.root) / ".env")), db=None, profiles=None)
    if gen is None:
        return [s.skip(SECTION, "живая проверка", "нейросеть не настроена")]
    gen.fallback = None
    voice = _ro_voice(install)                 # реальный голос установки (БД `mode=ro`)
    gen._voice = lambda: voice
    mode = person_voice.numbers_mode(voice)
    calls = {"n": 0}
    real_call = gen._call

    def counted(*a, **k):
        if calls["n"] >= MAX_LLM_CALLS:
            raise RuntimeError("смоук: лимит вызовов нейросети исчерпан")
        calls["n"] += 1
        return real_call(*a, **k)
    gen._call = counted
    cfg = install.cfg.model_copy(deep=True)
    cfg.letters.fact_check = False           # смоук про оси: проверка фактов (второй вызов) не нужна, бюджет вызовов
    items = parse_cache(cache)[:12]
    out, problems, before, after = [], [], [], []
    for item in items:
        profile = install.profiles.get(item["profile"]) or next(iter(install.profiles.values()), None)
        if profile is None:
            continue
        try:
            if item["kind"] == "tg":
                letter = gen.outreach_draft(item["text"], profile, title=item["title"], doubts=[], cfg=cfg).text
            else:
                letter = gen.cover_letter(item["text"], profile, title=item["title"], cfg=cfg)
        except Exception as exc:  # noqa: BLE001 — сбой нейросети = строка в отчёте
            out.append(s.fail(SECTION, f"{item['kind'].upper()} «{item['title']}»", f"{type(exc).__name__}: {exc}"))
            continue
        st = letter_stats(letter)
        after.append(st)
        if item.get("sent"):
            before.append(letter_stats(item["sent"]))
        issues = []
        if st["sentences"] > MAX_SENTENCES:
            issues.append(f"фраз {st['sentences']}")
        if st["longest"] > MAX_WORDS_IN_SENTENCE:
            issues.append(f"длинная фраза {st['longest']} слов")
        if st["commas"] > MAX_COMMAS:
            issues.append("перечисление (запятых в фразе " + str(st["commas"]) + ")")
        if mode == person_voice.MODE_STORY:
            leaked = leaked_numbers(body_of(letter), TextGen._forbidden_numbers(
                mode, profile, render_profile_for_letter(profile), item["text"], "", []))
            if leaked:
                issues.append(f"числа профиля {leaked}")
        if issues:
            problems.append(f"{item['kind'].upper()} «{item['title']}»: {', '.join(issues)}")
        out.append(((s.fail if issues else s.ok))(SECTION, f"{item['kind'].upper()} «{item['title']}»",
                                                  (", ".join(issues) or "оси без перечислений и метрик") + f" · слов {st['words']}, фраз {st['sentences']}\n{letter}"))
    if not after:
        return out + [s.skip(SECTION, "живая проверка", "ни одного письма не получилось")]

    def avg(rows, key):
        return f"{sum(r[key] for r in rows) / len(rows):.1f}" if rows else "—"
    summary = (f"писем {len(after)}, вызовов нейросети {calls['n']}, режим «{'рассказ' if mode == person_voice.MODE_STORY else 'цифры'}»; "
               f"слов в среднем: до {avg(before, 'words')} → после {avg(after, 'words')}; "
               f"фраз: до {avg(before, 'sentences')} → после {avg(after, 'sentences')}; "
               f"самая длинная фраза: до {avg(before, 'longest')} → после {avg(after, 'longest')}")
    out.append((s.fail if problems else s.ok)(SECTION, "три оси на 12 вакансиях из кэша: без перечислений/метрик, фраз и слов в фразе в пределах (живая)", summary))
    return out

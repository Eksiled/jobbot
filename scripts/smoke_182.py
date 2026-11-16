r"""Смоук #182 / B98 (письмо всегда на языке вакансии) — с ЖИВОЙ нейросетью, только чтение.

Реальные функции бота `TextGen.cover_letter` (HH) и `TextGen.outreach_draft` (TG «Написать») на 7 синтетических вакансиях
(русские и английские, включая «похожие на H2 и T1» из прогона 16.11), с тоном профиля (если одобрен) и без него. Для каждого
письма проверка: язык письма = язык вакансии, фраза про резюме (TG) на языке письма, обороты тона не на языке вакансии в
промпт не попали. Нужны ключ нейросети в `.env` корня установки (`--root`) и профиль в `config/`.
НЕ делает: вызовов Telegram/HH, записей в `data/` и БД (`TextGen` без БД), отправок, остановки/старта бота, Ollama-фолбэка.
Вызовов нейросети: до 2 на письмо (повтор по языку/стилю) → ≤ 14 + запас; жёсткий потолок `MAX_CALLS` = 20.

Запуск (живая нейросеть; в `scripts/smoke_live_checks.py` НЕ подключён — тот без сети):
`.venv\Scripts\python.exe scripts\smoke_182.py [--root <корень установки>] [--profile <ключ>]`.
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

SECTION = "#182"
MAX_CALLS = 20
REPO_ROOT = Path(__file__).resolve().parent.parent

# (метка, поток, язык вакансии, текст). Тексты синтетические и общие — без данных реальных компаний и людей.
VACANCIES = (
    ("H2-как: RU fintech, HH-функция", "cover", "ru",
     "Senior Recruiter (Full-Cycle) в международную FinTech-компанию. Лимассол, офис/гибрид. Закрытие позиций уровня "
     "Middle–C-level, сорсинг, работа с ATS. Плюсом опыт в iGaming/High-Risk, английский B2+. Зарплата не указана."),
    ("T1-как: RU web3, TG «Написать»", "outreach", "ru",
     "Ищем HR-менеджера/рекрутера IT в web3-проект. Задачи: поиск Rust/Go/ZK-инженеров, развитие HR-бренда в "
     "крипто-сообществе. Удалённо, full-time, 3000–4500 USD. Писать в личные сообщения."),
    ("RU HH: Head of HR", "cover", "ru",
     "Директор по персоналу в финтех-компанию. Построение HR-функции с нуля, найм, адаптация, оценка, "
     "компенсации. Удалённая работа, штат 150 человек, опыт руководства командой от 3 лет."),
    ("RU TG: рекрутер iGaming", "outreach", "ru",
     "Рекрутер в iGaming-компанию (удалённо). Полный цикл подбора IT и бизнес-ролей, сорсинг в LinkedIn и Telegram."),
    ("EN HH: Head of Talent", "cover", "en",
     "Head of Talent for a crypto exchange. Build and lead the recruiting team, own hiring plans for engineering and "
     "trading roles, partner with executives. Remote, full time, compensation up to 6000 USD per month."),
    ("EN TG: Technical Recruiter", "outreach", "en",
     "Technical Recruiter for a web3 startup, remote. Source and hire Solidity and Go engineers, run full-cycle hiring."),
    ("RU TG: HRBP без тона", "outreach", "ru",
     "HRBP в IT-компанию, удалённо. Сопровождение команд разработки, адаптация, развитие, работа с метриками "
     "вовлечённости. Английский от B1."),
)


class _RetryLog(logging.Handler):
    """Ловит WARN бота о повторной генерации по языку — смоук показывает, сработал ли повтор."""

    def __init__(self):
        super().__init__(logging.WARNING)
        self.language_retry = False

    def emit(self, record):
        if "язык письма не совпал" in record.getMessage():
            self.language_retry = True


def _res():
    from scripts import smoke_live_checks as s
    return s


def check_letter(label: str, kind: str, lang: str, text: str, gen, profile, cfg, tone, calls: list) -> list:
    """Одно письмо: генерация настоящей функцией бота и три проверки. Возвращает `Result`ы."""
    from core.letter_lang import is_russian, text_language, tone_for_language

    s = _res()
    russian = lang == "ru"
    what = f"{label} · {'tone' if tone else 'neutral'}"
    if is_russian(text) is not russian:
        return [s.fail(SECTION, what, "смоук-вакансия определилась не на заявленном языке")]
    if len(calls) >= MAX_CALLS:
        return [s.skip(SECTION, what, f"достигнут потолок вызовов {MAX_CALLS}")]
    before, log = len(calls), _RetryLog()
    logging.getLogger("jobbot").addHandler(log)
    try:
        if kind == "cover":
            letter = gen.cover_letter(text, profile, cfg=cfg, tone=tone)
        else:
            letter = gen.outreach_draft(text, profile, with_signature=False, has_cv=True, doubts=[], cfg=cfg, tone=tone).text
    finally:
        logging.getLogger("jobbot").removeHandler(log)
    used = len(calls) - before
    retry = "повтор по языку: ДА (первый вариант был не на языке вакансии)" if log.language_retry else "повтора по языку не было"
    detected = text_language(letter)
    problems = []
    if detected is None:
        problems.append("язык письма не определился (слишком коротко)")
    elif detected != lang:
        problems.append(f"язык письма {detected}, вакансии {lang}")
    if kind == "outreach":
        wrong_cv = ("CV attached", "happy to send my CV") if russian else ("Резюме во вложении", "Могу прислать резюме")
        problems += [f"фраза про резюме не на языке письма: «{p}»" for p in wrong_cv if p.lower() in letter.lower()]
    filtered = tone_for_language(tone, russian)
    if tone is not None and filtered is not None:
        for name in ("phrases", "openings", "closings"):
            foreign = set(getattr(tone, name)) - set(getattr(filtered, name))
            problems += [f"оборот тона не на языке вакансии остался в письме: «{item}»"
                         for item in foreign if item and item in letter]
    head = letter.replace("\n", " ")[:90]
    return [s.fail(SECTION, what, "; ".join(problems) + f" | {head}") if problems
            else s.ok(SECTION, what, f"{lang}=письмо {detected} · вызовов {used} · {retry} · «{head}…»")]


def check_182(install, root: Path, profile_key: str | None = None) -> list:
    """Все письма смоука #182 на живой нейросети. `install` — как у `smoke_live_checks.load_install`."""
    s = _res()
    from core import config as c
    from core.text_gen import build_textgen, profile_tone

    profiles = dict(install.profiles) if install is not None else {}
    if not profiles:   # конфиг без привязок resumes: берём локальные профили `config/profile.<ключ>.local.yaml`
        for path in sorted((root / "config").glob("profile.*.local.yaml")):
            profiles[path.name.split(".")[1]] = c.Profile.model_validate(c._read_yaml(path))
    if install is None or not profiles:
        return [s.skip(SECTION, "смоук #182", "нет профиля установки")]
    key = profile_key if profile_key in profiles else next(iter(profiles))
    profile = profiles[key]
    settings = c.Settings(_env_file=str(root / ".env"))
    gen = build_textgen(install.cfg.models, settings, db=None, profiles=None)
    if gen is None:
        return [s.skip(SECTION, "смоук #182", "нейросеть недоступна (нет ключа в .env)")]
    gen.fallback = None   # без Ollama: смоук проверяет основной провайдер

    calls: list = []
    original = gen._call

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    gen._call = counted

    approved = profile_tone(profile, install.cfg)
    results = []
    for label, kind, lang, text in VACANCIES:
        # последнюю вакансию — без тона (нейтральный режим), остальные — с тоном профиля (если он одобрен)
        tone = None if label.endswith("без тона") else approved
        try:
            results += check_letter(label, kind, lang, text, gen, profile, install.cfg, tone, calls)
        except Exception as exc:  # noqa: BLE001 — сбой сети/нейросети = ❌ с причиной, не вердикт о языке
            results.append(s.fail(SECTION, label, f"{type(exc).__name__}: {exc}"))
    results.append(s.ok(SECTION, "вызовов нейросети", f"{len(calls)} из {MAX_CALLS}")
                   if len(calls) <= MAX_CALLS else s.fail(SECTION, "вызовов нейросети", f"{len(calls)} > {MAX_CALLS}"))
    results.append(s.ok(SECTION, "тон профиля", "одобрен" if approved else "не одобрен (все письма нейтральные)"))
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Смоук #182: язык письма = язык вакансии (живая нейросеть, чтение).")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="корень установки (.env, config/)")
    parser.add_argument("--profile", default=None, help="ключ профиля (по умолчанию — первый)")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.path.insert(0, str(REPO_ROOT))
    s = _res()
    root = args.root.resolve()
    results = check_182(s.load_install(root), root, args.profile)
    print(s.format_report(results))
    return s.exit_code(results)


if __name__ == "__main__":
    sys.exit(main())

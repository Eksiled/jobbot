"""Смоук #298: письмо целиком по образцам профиля. Без отправок и записей в установку.

Офлайн-проверка выполняется всегда. Живая часть требует `JOBBOT_SMOKE_LLM=1` (или CLI `--live`),
читает профиль, CV и вакансии установки и делает не больше 30 вызовов DeepSeek. Отчёт пишется только
в текущий репозиторий/worktree, по умолчанию `docs/letters-eval-24nov-298.md`.
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import letter_cv  # noqa: E402
from core.letter_whole import generate  # noqa: E402
from core.text_gen import build_textgen, validation_warnings  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
KEYS = ("all3", "86897", "139690189", "139623139", "93890", "93149")
MAX_CALLS = 30
DEFAULT_OUT = "letters-eval-24nov-298.md"
FIXTURES = (
    {"n": 139623139, "kind": "HH", "lang": "RU",
     "title": "HR-менеджер / специалист по подбору и координации персонала", "profile": "",
     "text": ("HR-менеджер / специалист по подбору и координации персонала. Удалённая работа.\n\nЧто нужно делать\n"
              "Подбор персонала: размещение вакансий и поиск кандидатов на площадках.\nПервичные интервью с кандидатами.\n"
              "Подготовка оффера и сопровождение кандидата до выхода на работу.\nОнбординг новых сотрудников.\n"
              "Ведение и пополнение базы кандидатов.\nКонтроль и анализ отчётности сотрудников.\n"
              "Разработка и поддержка регламентов.\nHR-отчётность.")},
    {"n": 139690189, "kind": "HH", "lang": "RU",
     "title": "Рекрутер / Talent Acquisition Manager (Digital, Sales, Executive Search)", "profile": "",
     "text": (REPO / "tests" / "fixtures" / "letters" / "hh_139690189.txt").read_text(encoding="utf-8")},
)
HINTS = re.compile(
    r"поэтому|помогает|помогло|да[её]т результат|\bсама?\b|лично|уникальн\w*|"
    r"страст\w*|ценю возможность|идеально|passionate|thrilled|excited|leverage|"
    r"proven track record|personally", re.I,
)


class CallLimit(RuntimeError):
    pass


def default_root() -> Path:
    """Корень установки для worktree `<установка>/worktrees/<ветка>`; иначе сам репозиторий."""
    here = REPO
    return here.parents[1] if here.parent.name == "worktrees" else here


def _ro_voice(install) -> dict:
    """Исторический помощник прототипа r4: голос установки читается из БД `mode=ro`."""
    from core import person_voice

    path = Path(install.root) / "data" / "db.sqlite"
    if not path.is_file():
        return {}

    class ReadOnlyDB:
        def __init__(self, conn):
            self.conn = conn

        def get_meta(self, key):
            row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            return row[0] if row else None

    with sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True) as conn:
        return person_voice.load(ReadOnlyDB(conn))


def _offline():
    from scripts.smoke_live_checks import fail, ok

    replies = iter((
        '{"language":"ru","tasks":[{"task":"Подбор","cv_lines":[1]}],"asks":[]}',
        "Здравствуйте!\nОткликаюсь на вакансию рекрутера.\nПодбирал специалистов полного цикла.\nБуду рад созвониться.",
        '{"ok":true,"issues":[]}',
    ))
    result = generate(
        call=lambda *_: next(replies), samples=["Первый образец", "Второй образец"],
        cv_texts=["Подбирал специалистов полного цикла."], vacancy_text="Вакансия рекрутера, удалённая работа.",
        russian=True, facts={}, code_lines=[],
    )
    valid = not result.check_failures and not result.judge_warnings and bool(result.text)
    return [ok("#298", "офлайн: разбор, письмо, судья", "три вызова, замечаний нет") if valid
            else fail("#298", "офлайн: разбор, письмо, судья", str(result))]


def check_298(install) -> list:
    from scripts.smoke_live_checks import fail, ok, skip

    results = _offline()
    if install is None or os.environ.get("JOBBOT_SMOKE_LLM") != "1":
        return results + [skip("#298", "шесть вакансий прототипа", "нужны установка и JOBBOT_SMOKE_LLM=1")]
    try:
        report = run_live(Path(install.root), install=install)
        return results + [ok("#298", "шесть вакансий прототипа", f"отчёт: {report}")]
    except Exception as exc:  # noqa: BLE001 — сбой живого смоука должен попасть в отчёт
        return results + [fail("#298", "шесть вакансий прототипа", f"{type(exc).__name__}: {exc}")]


def _cv_path(install, key: str) -> str:
    binding = next((item for item in install.cfg.resumes if item.key == key), None)
    return binding.cv_path if binding is not None else install.cfg.cv_path


def run_live(root: Path, *, install=None, profile_key: str = "", out: Path | None = None) -> Path:
    from core.config import Settings
    from scripts.proto_letters_74a import load_vacancies
    from scripts.smoke_live_checks import load_install

    install = install or load_install(root)
    if profile_key:
        if profile_key not in install.profiles:
            raise ValueError(f"профиль {profile_key!r} не найден")
    else:
        profile_key = next((key for key, profile in install.profiles.items()
                            if 2 <= len(profile.letter_samples) <= 3 and _cv_path(install, key)), "")
    if not profile_key:
        raise ValueError("нужен профиль с 2-3 letter_samples и CV")
    profile = install.profiles[profile_key]
    cv_texts = letter_cv.cv_texts(root, _cv_path(install, profile_key))
    if not cv_texts:
        raise ValueError("CV профиля не прочитано")
    items = load_vacancies(root, list(KEYS))
    gen = build_textgen(install.cfg.models, Settings(_env_file=str(root / ".env")),
                        db=None, profiles=install.profiles)
    if gen is None:
        raise RuntimeError("нейросеть не настроена")
    original = gen._call
    calls = 0

    def counted(*args, **kwargs):
        nonlocal calls
        if calls >= MAX_CALLS:
            raise CallLimit(f"лимит {MAX_CALLS} вызовов")
        calls += 1
        return original(*args, **kwargs)

    gen._call = counted
    sections = ["# Письма целиком #298", "", f"Профиль: {profile_key}; лимит: {MAX_CALLS} вызовов.", ""]
    try:
        for item in items:
            sections += [f"## {item['title']} · {item['key']}", ""]
            if not item["text"]:
                sections += ["Вакансия не найдена в БД установки.", ""]
                continue
            try:
                if item["kind"] == "HH":
                    draft = gen.cover_letter_draft(item["text"], profile, item["title"],
                                                   cfg=install.cfg, cv_texts=cv_texts)
                else:
                    draft = gen.outreach_draft(item["text"], profile, with_signature=False,
                                               has_cv=True, doubts=[], cfg=install.cfg,
                                               cv_texts=cv_texts, email=bool(item.get("email")))
                warnings = validation_warnings(draft)
                attempts = draft.report.get("attempts", [])
                words = attempts[-1].get("words", "не измерено") if attempts else "не измерено"
                sections += ["```text", draft.text, "```", "",
                             f"Слов в основной части: {words}; попыток: {len(attempts)}.",
                             "Пометки: " + ("; ".join(warnings) or "нет"),
                             "Вычитка: " + (", ".join(HINTS.findall(draft.text)) or "подсказок нет"), ""]
            except CallLimit:
                raise
            except Exception as exc:  # noqa: BLE001 — остальные вакансии всё равно попадают в отчёт
                sections += [f"Ошибка: {type(exc).__name__}: {exc}", ""]
    except CallLimit:
        sections += ["**Лимит вызовов исчерпан; оставшиеся вакансии не запускались.**", ""]
    sections += [f"Вызовов нейросети: {calls}.", ""]
    out = out or REPO / "docs" / DEFAULT_OUT
    if not out.is_absolute():
        out = REPO / out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(sections), encoding="utf-8")
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=default_root())
    parser.add_argument("--profile", default="")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    if not args.live and os.environ.get("JOBBOT_SMOKE_LLM") != "1":
        for result in _offline():
            print(f"{result.status}: {result.what} — {result.detail}")
        return 0
    print(run_live(args.root.resolve(), profile_key=args.profile, out=args.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

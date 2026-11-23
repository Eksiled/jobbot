"""Сравнение экспериментальных писем с действующим конструктором без отправок."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config import Settings  # noqa: E402
from core.cv_read import read_cv  # noqa: E402
from core.letter_build import parse_judge  # noqa: E402
from core.letter_lang import is_russian  # noqa: E402
from core.relocation import work_format  # noqa: E402
from core.scoring_v2 import EMPLOYMENT_PREFERENCES, FORMAT_PREFERENCES, read_selection  # noqa: E402
from core.text_gen import (  # noqa: E402
    _REMOTE_LINE,
    _REMOTE_LINE_FULL,
    _scoring_attr,
    _where,
    build_textgen,
    profile_company_names,
)
from scripts.smoke_262 import FIXTURES, _ro_voice, default_root  # noqa: E402
from scripts.smoke_live_checks import load_install  # noqa: E402

ALL3_TEXT = """💰 180 000 – 280 000 ₽ на руки (≈ 2 000–3 000 € net, зависит от опыта)
🏢 All3 — строительно-технологическая компания: свой софт для проектирования, робототехника, производство и строительные проекты в Европе
📍 Белград, гибрид
✈️ Помогаем с релокацией, есть релокационный пакет
🎯 Что важно: от 2–3 лет в рекрутменте полного цикла; опыт международного найма: Европа, UK; сильный сорсинг: умеешь находить кандидатов, которые сами не ищут работу; умеешь разобраться в профиле роли и аргументированно работать с нанимающим менеджером; английский B2–C1: интервью и переписка с кандидатами; работаешь с цифрами: воронка, конверсии, сроки
🛠 Задачи: вести одновременно в среднем 6–9 вакансий разного приоритета, полный цикл от брифа до выхода кандидата. Найм в Сербию, Германию, UK и другие страны. Роли разные: инженеры, разработчики, производство, стройка, финансы, юристы, бэк-офис; вместе с нанимающими менеджерами формировать профиль вакансии; сорсить, проводить скрининги, вести кандидатов до оффера; вести воронку и отчётность в ATS (Huntflow); участвовать в выстраивании процессов рекрутмента: SLA, метрики, автоматизация
💬 Ты придёшь в команду из двух рекрутеров и будешь подчиняться мне. Сейчас мы перестраиваем рекрутмент и системно настраиваем процессы и инструменты. Вакансий много, они разные, часто с узкими воронками. Ищем человека, который не ждёт откликов, а сам находит сильных кандидатов и уверенно ведёт процесс с нанимающими менеджерами."""

VOICE_SAMPLES = (
    """Добрый день. Увидел вакансию рекрутера - откликаюсь.
6 лет в IT-рекрутменте полного цикла, включая финтех и крипто. В крипто-продукте закрывал Smart Contract, Backend, DevOps, ML/DL и C-level.
По доменам последний год плотно работал с trading-сегментом и HFT-командами. Прекрасно разбираюсь в технических и бизнесовых ролях, больше подробностей в CV.
Буду рад созвониться, если мой профиль подойдет, спасибо.""",
    """Здравствуйте! Увидел вакансию руководителя направления по подбору в БКС Банк.
6 лет в рекрутменте, специализация - C-level и hard-to-fill в финтехе, крипте, HFT. Executive search: закрыл 6 из 6 мандатов C-level (CEO, COO, CMO, CPO). Английский C1.
Имею опыт выстраивания процессов в IT-кластере банка.
Запускал recruitment-as-a-service: нанял и обучил команду из 5, внедрил KPI и бонусы, командный результат 6,3 оффера/мес при 66% acceptance на hard-to-fill. В IT-кластере необанка команда из 4 рекрутеров закрывала 12 офферов/мес, кластер вырос вдвое до 200 человек.
Буду рад созвониться, если профиль подойдет, спасибо.""",
    """Здравствуйте!
Ищу роль IT-рекрутера полного цикла, 6 лет в подборе и executive search. Работал с доменами Fintech / Hft / Crypto / Trading, основной упор на технические и high-value бизнесовые роли.
В продуктовой компании перестроил процесс найма под внешних заказчиков и настроил под него новую ATS. Там же закрывал C-level и редкие роли для клиентов в финтехе и крипте.
Буду рад пообщаться, если мой профиль подойдет.""",
)

KEYS = ("all3", "86897", "139690189", "139623139", "93890", "93149")
PROMPT_VERSION = "v5"
MAX_BODY_WORDS = 110
NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
SALARY = re.compile(
    r"₽|\$|€|руб|зарплат|з\s*/\s*п|оклад|salary|compensation|"
    r"\b(?:net|gross)\b|[kк]\s*/\s*(?:мес|month)", re.I
)
HINTS = re.compile(
    r"поэтому|помогает|помогло|да[её]т результат|\bсама?\b|лично|уникальн\w*|"
    r"страст\w*|ценю возможность|идеально|passionate|thrilled|excited|leverage|"
    r"proven track record|personally", re.I
)


class CallLimit(BaseException):
    """Лимит не должен поглощаться обработчиками ошибок конструктора."""


def numbers(text: str) -> set[str]:
    return {n.replace(",", ".") for n in NUMBER.findall(text)}


def profile_facts(profile, russian: bool) -> dict:
    fmt = _scoring_attr(profile, "format_preference")
    employment = _scoring_attr(profile, "employment_preference")
    return {
        "имя": profile.name or "",
        "местоположение": _where(profile, russian),
        "формат": ("удалённая" if russian else "remote") if fmt == "remote_only" else "",
        "занятость": ("полная занятость" if russian else "full-time")
        if employment == "full_time" else "",
        "telegram": str(profile.contacts.get("telegram") or ""),
    }


def analysis_prompt(vacancy: str, lines: list[str]) -> str:
    numbered = "\n".join(f"{i}. {line}" for i, line in enumerate(lines, 1))
    return (
        "Определи 1-2 конкретные главные задачи найма, не общий список требований. "
        "Для каждой укажи только номера строк CV, прямо отвечающих задаче, или []. "
        "В asks перечисли прямые просьбы к соискателю, например что рассказать в отклике; "
        "если их нет, верни []. Язык вакансии: ru или en. Только JSON: "
        '{"language":"ru|en","tasks":[{"task":"...","cv_lines":[1]}],"asks":["..."]}.\n'
        f"ВАКАНСИЯ:\n{vacancy}\nCV ПО СТРОКАМ:\n{numbered}"
    )


def parse_analysis(reply: str, lines: list[str]) -> dict | None:
    start = (reply or "").find("{")
    if start < 0:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(reply[start:])
        if (not isinstance(data, dict) or data.get("language") not in ("ru", "en")
                or not isinstance(data.get("tasks"), list) or not 1 <= len(data["tasks"]) <= 2
                or not isinstance(data.get("asks"), list)):
            return None
        tasks = []
        for task in data["tasks"]:
            if (not isinstance(task, dict) or not isinstance(task.get("task"), str)
                    or not task["task"].strip() or not isinstance(task.get("cv_lines"), list)):
                return None
            indices = [n for n in task["cv_lines"] if type(n) is int and 1 <= n <= len(lines)]
            tasks.append({"task": task["task"], "cv_lines": indices})
        if not all(isinstance(ask, str) for ask in data["asks"]):
            return None
        return {"language": data["language"], "tasks": tasks, "asks": data["asks"]}
    except (ValueError, TypeError):
        return None


def analysis_text(analysis: dict, lines: list[str]) -> str:
    parts = []
    for task in analysis["tasks"]:
        quotes = "\n".join(
            f'  «{lines[n - 1]}»' for n in task["cv_lines"] if type(n) is int and 1 <= n <= len(lines)
        ) or "  нет"
        parts.append(f'{task["task"]}:\n{quotes}')
    parts.append("Просьбы: " + ("; ".join(analysis["asks"]) or "нет"))
    return "\n".join(parts)


def letter_prompt(item: dict, analysis: dict, lines: list[str], cv: str, facts: dict) -> str:
    samples = "\n\n".join(VOICE_SAMPLES)
    subject = (
        "Первая строка - Тема: ... (для английского Subject: ...), короткая тема письма."
        if item["email"] else ""
    )
    return (
        "Ниже три письма, которые этот человек написал и отправил сам. Это его голос: длина "
        "фраз, как он начинает и заканчивает, как называет опыт. Пиши так же. Содержание "
        "образцов не копируй - факты бери только из резюме.\n"
        f"{samples}\n\nВАКАНСИЯ:\n{item['text']}\n\nАНАЛИЗ И ЦИТАТЫ CV:\n"
        f"{analysis_text(analysis, lines)}\n\nПОЛНОЕ CV:\n{cv}\n\n"
        f"ФАКТЫ ПРОФИЛЯ:\n{json.dumps(facts, ensure_ascii=False)}\n\n"
        "Структура: приветствие, затем кто я в одной строке (роль и годы из CV). "
        "Далее 1-2 коротких абзаца: сначала ответь на главную задачу и прямую просьбу, "
        "Дай 2-3 факта из CV. Первым - факт, который прямо отвечает на главную задачу вакансии "
        "из разбора (или на её прямую просьбу), затем 1-2 других по убыванию важности для этой "
        "вакансии. Основная часть письма - до 110 слов. Используй числа из CV. "
        "Формулировки бери из CV, а не из текста вакансии: слова вакансии в письмо не переноси, "
        "кроме названия роли в первой строке. "
        "Пиши о своём опыте от первого лица. О вакансии - только в первой строке, как в образцах; "
        "не пересказывай вакансию и не объясняй, зачем приводишь факт. "
        "Домены, инструменты и роли "
        "из образцов - только пример голоса; факты бери только из CV. "
        "Строки о формате работы и городе не пиши - их добавит код. "
        "Прошлый опыт - в прошедшем времени, настоящее время только для текущей роли. "
        "Цифры команды или функции называй командными ('команда закрывала...'). "
        "Каждый факт - со своим местом работы, факты из разных мест не соединяй в одну фразу. "
        "О себе пиши только то, что есть в CV; требования вакансии не пересказывай как свои качества. "
        + ("Письмо пиши на русском языке. " if item["russian"] else "Write the letter in English. ")
        + "Заверши коротко, как в образцах. Прошлых работодателей называй по типу продукта "
        "или домена, без названий компаний. Не упоминай зарплату и деньги. Между словами "
        "используй дефис с пробелами: ' - '. Сохраняй голос. "
        "Пиши без буквы ё, как в образцах. "
        "Контакты и подпись не пиши: Telegram добавит код. "
        f"{subject} Ответ - только текст письма."
    )


def judge_prompt(cv: str, facts: dict, letter: str, vacancy: str) -> str:
    return (
        "Проверь целое письмо на точность по полному CV и разрешённым фактам профиля. "
        f"CV:\n{cv}\nФАКТЫ ПРОФИЛЯ:\n{json.dumps(facts, ensure_ascii=False)}\n"
        f"ВАКАНСИЯ (куда пишем):\n{vacancy}\nПИСЬМО:\n{letter}\n"
        "Ищи только три класса: 1) новый факт: домен, задача, инструмент, роль, результат, "
        "обязанность или мотив, отсутствующие в источнике; 2) завышение роли, уровня или "
        "ответственности: координация не руководство, участие не единоличное владение, "
        "доработка существующего не создание с нуля; внедрил и сделал могут быть синонимами; "
        "3) подмена смысла, в том числе этапа процесса или объекта работы. "
        "Сюда же - склейка: факты из разных мест работы или периодов CV поданы в одной фразе "
        "или одном абзаце как один опыт (например, строки одной роли приписаны другой роли "
        "или другому месту работы). "
        "Не считай расхождением синонимы без смены уровня, перефраз, пропуск деталей, "
        "смену порядка слов, расшифровку без смены смысла, приветствие, завершение, "
        "строки формата и города. Упоминания самой вакансии, нанимающей компании, её домена, "
        "продукта и названия роли не являются расхождениями. Замена собственного названия "
        "прошлого работодателя или продукта из CV на общий тип (например, 'крупная продуктовая "
        "компания', 'крипто-продукт', 'IT-кластер банка', 'крупный продуктовый холдинг') "
        "обязательна: письмо никогда не называет работодателей. Это не расхождение, если тип "
        "не противоречит CV. Текст каждого замечания - короткий, до 20 слов. Ответ только JSON: "
        '{"ok": true, "issues": [{"class": 1, "text": "описание", '
        '"is_discrepancy": true}]}. При ok=true issues пустой; '
        "is_discrepancy=true только для одного из трёх классов."
    )


def split_letter(reply: str, email: bool) -> tuple[str, str, list[str]]:
    text = (reply or "").strip()
    subject = ""
    failures = []
    if email:
        first, sep, rest = text.partition("\n")
        if re.match(r"^(?:Тема|Subject):\s*\S", first, re.I):
            subject, text = first.strip(), rest.strip() if sep else ""
        else:
            failures.append("тема: нужна первая строка Тема: или Subject:")
    if not text:
        failures.append("письмо: пустой текст")
    return subject, text, failures


def format_lines(profile, vacancy_text: str, russian: bool) -> list[str]:
    if not russian:
        return []
    fmt = work_format(vacancy_text)
    remote_line = ""
    if read_selection(_scoring_attr(profile, "format_preference"), FORMAT_PREFERENCES) == ("remote_only",):
        employment = read_selection(_scoring_attr(profile, "employment_preference"), EMPLOYMENT_PREFERENCES)
        remote_line = _REMOTE_LINE_FULL if employment == ("full_time",) else _REMOTE_LINE
    where = _where(profile, True)
    lines = [remote_line] if fmt in ("remote", "unclear") and remote_line else []
    if where:
        lines.append(f"Нахожусь {where}.")
    return [line.replace("ё", "е").replace("Ё", "Е") for line in lines]


def prepare_body(body: str, inserted_lines: list[str]) -> str:
    lines = []
    for line in body.splitlines():
        cleaned = re.sub(
            r"(^\s*|(?<=[.!?])\s+)(?:Рассматриваю удал|Нахожусь|Based in|I'm based|I am based)"
            r"[^.!?]*[.!?]",
            r"\1", line, flags=re.I,
        )
        if cleaned.strip() or cleaned == line:
            lines.append(cleaned.strip() if cleaned != line else cleaned)
    while lines and not lines[-1].strip():
        lines.pop()
    if sum(bool(line.strip()) for line in lines) >= 2:
        lines[-1:-1] = inserted_lines
    else:
        lines.extend(inserted_lines)
    return "\n".join(lines)


def is_intro_line(line: str) -> bool:
    """Короткая строка о вакансии после отдельного приветствия (до 15 слов), а не абзац, где встретилось «вакансий»."""
    return bool(re.search(r"ваканси|vacanc", line, re.I)) and len(re.findall(r"\w+", line)) <= 15


def body_words(body: str, format_lines: list[str]) -> int:
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    lines = lines[1:]
    if lines and is_intro_line(lines[0]):
        lines = lines[1:]
    lines = [line for line in lines if line not in format_lines]
    return len(re.findall(r"\w+", "\n".join(lines[:-1])))


def vacancy_copy(letter_body: str, vacancy_text: str, cv_text: str) -> list[str]:
    lines = letter_body.splitlines()
    if lines and re.match(r"^\s*(?:Тема|Subject):", lines[0], re.I):
        lines = lines[1:]
    first = next((i for i, line in enumerate(lines) if line.strip()), len(lines))
    remaining = lines[first + 1:]
    second = next((i for i, line in enumerate(remaining) if line.strip()), len(remaining))
    if second < len(remaining) and is_intro_line(remaining[second]):
        remaining = remaining[second + 1:]
    words = re.findall(r"\w+", "\n".join(remaining))
    lowered = [word.lower() for word in words]

    def grams(text: str) -> set[tuple[str, ...]]:
        tokens = re.findall(r"\w+", text.lower())
        return {tuple(tokens[i:i + 4]) for i in range(len(tokens) - 3)}

    copied = grams(vacancy_text) - grams(cv_text)
    covered = [False] * len(words)
    for i in range(len(words) - 3):
        if tuple(lowered[i:i + 4]) in copied:
            covered[i:i + 4] = [True] * 4
    fragments = []
    seen = set()
    start = None
    for i, marked in enumerate([*covered, False]):
        if marked and start is None:
            start = i
        elif not marked and start is not None:
            fragment = " ".join(words[start:i])
            normalized = " ".join(lowered[start:i])
            if normalized not in seen:
                fragments.append(fragment)
                seen.add(normalized)
            start = None
    return fragments


def code_checks(text: str, cv: str, names: list[str]) -> list[str]:
    failures = []
    extra = sorted(numbers(text) - numbers(cv))
    if extra:
        failures.append("числа вне CV: " + ", ".join(extra))
    found = [name for name in names if name and re.search(
        rf"(?<!\w){re.escape(name)}(?!\w)", text, re.I
    )]
    if found:
        failures.append("названия работодателей: " + ", ".join(found))
    if re.search(r",\s*(?:а\s+не\s|rather than\s|not\s+(?!only\b))", text, re.I):
        failures.append("конструкция «X, а не Y»")
    if SALARY.search(text):
        failures.append("зарплата или валюта")
    if "—" in text:
        failures.append("длинное тире")
    return failures


def correction(failures: list[str], cv: str) -> str:
    return (
        "При новой попытке сохрани смысл CV и исправь замечания: "
        + "; ".join(failures)
        + ". Числа бери только из CV: " + ", ".join(sorted(numbers(cv)))
        + ". Опыт называй типом продукта, используй дефис с пробелами."
        + (" Короче: 2-3 факта, основная часть до 110 слов."
           if any(failure.startswith("длина:") for failure in failures) else "")
    )


class Cache:
    """Сохранение результатов и счётчиков после каждой стадии."""

    def __init__(self, path: Path, fresh: bool, maximum: int):
        self.path = path
        self.entries = json.loads(path.read_text(encoding="utf-8")) if path.exists() and not fresh else {}
        self.maximum = maximum
        self.run = {"analysis": 0, "letter": 0, "judge": 0, "builder": 0}
        self.key = ""
        self.stage = ""

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.entries, ensure_ascii=False, indent=2), encoding="utf-8")

    def entry(self, key: str) -> dict:
        return self.entries.setdefault(key, {"calls": {}})

    def count(self):
        if sum(self.run.values()) >= self.maximum:
            raise CallLimit
        self.run[self.stage] += 1
        calls = self.entry(self.key)["calls"]
        calls[self.stage] = calls.get(self.stage, 0) + 1
        self.save()


def load_vacancies(root: Path, keys: list[str]) -> list[dict]:
    fixtures = {str(item["n"]): item for item in FIXTURES}
    tg = [key for key in keys if key not in fixtures and key != "all3"]
    rows = {}
    if tg:
        uri = (root / "data" / "db.sqlite").resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True) as conn:
            for key in tg:
                row = conn.execute("SELECT text FROM tg_vacancies WHERE id = ?", (int(key),)).fetchone()
                if row and row[0]:
                    rows[key] = row[0]
    items = []
    for key in keys:
        if key == "all3":
            item = {"text": ALL3_TEXT, "title": "All3", "kind": "EMAIL", "email": True}
        elif key in fixtures:
            item = {**fixtures[key], "email": False}
        else:
            text = rows.get(key, "")
            item = {"text": text, "title": text.splitlines()[0][:120] if text else key,
                    "kind": "TG", "email": False}
        item["key"] = key
        item["russian"] = is_russian(item["text"])
        items.append(item)
    return items


def generate_analysis(cache: Cache, gen, model: str, item: dict, lines: list[str]) -> dict:
    key = f"{item['key']}|analysis|shared"
    entry = cache.entry(key)
    cache.key, cache.stage = key, "analysis"
    while "analysis" not in entry and entry.get("tries", 0) < 2:
        reply = gen._call(model, analysis_prompt(item["text"], lines), 700, temperature=0.2)
        entry["tries"] = entry.get("tries", 0) + 1
        parsed = parse_analysis(reply, lines)
        if parsed is not None:
            entry["analysis"] = parsed
        cache.save()
    if "analysis" not in entry:
        entry["error"] = "анализ: ответ не разобран после двух попыток"
        cache.save()
    else:
        for task in entry["analysis"]["tasks"]:
            task["cv_lines"] = [n for n in task["cv_lines"]
                                if type(n) is int and 1 <= n <= len(lines)]
    return entry


def generate_letter(cache: Cache, gen, model: str, item: dict, analysis: dict,
                    lines: list[str], cv: str, all_cv: str, facts: dict, names: list[str],
                    temp: float, profile) -> dict:
    key = f"{item['key']}|letter|{temp}|{PROMPT_VERSION}"
    entry = cache.entry(key)
    attempts = entry.setdefault("attempts", [])
    cache.key = key
    while not entry.get("complete"):
        if len(attempts) >= 3 and (attempts[-1]["judged"] or attempts[-1]["failures"]):
            entry["complete"] = True
            cache.save()
            break
        if attempts and not attempts[-1]["failures"] and not attempts[-1]["judged"]:
            attempt = attempts[-1]
            whole = "\n".join(x for x in (attempt["subject"], attempt["body"]) if x)
            cache.stage = "judge"
            verdict = parse_judge(gen._call(
                model, judge_prompt(cv, facts, whole, item["text"]), 900, temperature=0.0
            ))
            attempt["judged"] = True
            attempt["failures"].extend(["судья: ответ не разобран"] if verdict is None else verdict)
            entry["complete"] = not attempt["failures"] or len(attempts) >= 3
            cache.save()
            continue
        prompt = letter_prompt(item, analysis, lines, cv, facts)
        if attempts:
            prompt += "\n" + correction(attempts[-1]["failures"], all_cv)
        cache.stage = "letter"
        reply = gen._call(model, prompt, 700, temperature=temp)
        subject, body, failures = split_letter(reply, item["email"])
        body_is_russian = is_russian(body)
        if not body and "письмо: пустой текст" not in failures:
            failures.append("письмо: пустой текст")
        copied = vacancy_copy(body, item["text"], all_cv)
        if copied:
            failures.append("перенос из вакансии: " + ", ".join(f"«{fragment}»" for fragment in copied))
        inserted_lines = format_lines(profile, item["text"], item["russian"])
        body = prepare_body(body, inserted_lines)
        if body_is_russian != item["russian"]:
            failures.append("язык: письмо не на языке вакансии")
        whole = "\n".join(x for x in (subject, body) if x)
        failures.extend(code_checks(whole, all_cv, names))
        word_count = body_words(body, inserted_lines)
        if word_count > MAX_BODY_WORDS:
            failures.append(f"длина: {word_count} слов (больше {MAX_BODY_WORDS})")
        attempt = {"subject": subject, "body": body, "telegram": facts["telegram"],
                   "failures": failures, "judged": False}
        attempts.append(attempt)
        entry["complete"] = bool(failures) and len(attempts) >= 3
        cache.save()
    return entry


def generate_builder(cache: Cache, gen, install, profile, voice: dict, item: dict,
                     cv_texts: list[str]) -> dict:
    key = f"{item['key']}|builder|shared"
    entry = cache.entry(key)
    if "letter" not in entry:
        cache.key, cache.stage = key, "builder"
        gen._voice = lambda: voice
        if item["kind"] in ("HH", "EMAIL"):
            draft = gen.cover_letter_draft(item["text"], profile, item["title"],
                                           cfg=install.cfg, cv_texts=cv_texts)
        else:
            draft = gen.outreach_draft(item["text"], profile, with_signature=False, has_cv=True,
                                       doubts=[], cfg=install.cfg, cv_texts=cv_texts)
        entry["letter"] = draft.text
        cache.save()
    return entry


def render_previous(cache: Cache, key: str, temp: float, version: str, run: str) -> list[str]:
    attempts = cache.entries.get(f"{key}|letter|{temp}|{version}", {}).get("attempts", [])
    out = [f"### Письмо {run}", ""]
    if attempts:
        final = attempts[-1]
        text = "\n".join(x for x in (final["subject"], final["body"]) if x)
        if final.get("telegram"):
            text = f"{text}\nTelegram: {final['telegram']}".strip()
        out.extend(["```text", text, "```"])
        previous_format = [line.strip() for line in final["body"].splitlines()
                           if line.strip().startswith(("Рассматриваю удал", "Нахожусь"))]
        out.append(f"Слов в основной части: {body_words(final['body'], previous_format)}")
        if final.get("failures"):
            out.append("НЕ ПРОШЛО: " + "; ".join(final["failures"]))
    else:
        out.append("нет в кэше")
    out.append("")
    return out


def render(items: list[dict], cache: Cache, model: str, temps: list[float],
           lines_by_key: dict, limited: bool, skip_builder: bool, profile) -> str:
    total = {stage: 0 for stage in cache.run}
    for entry in cache.entries.values():
        for stage, count in entry.get("calls", {}).items():
            if stage in total:
                total[stage] += count
    counts = lambda values: ", ".join(f"{k}: {v}" for k, v in values.items())  # noqa: E731
    out = ["# Сравнение писем #74a", "", f"Дата: {date.today()}; модель: {model}",
           f"Вызовы за запуск: {sum(cache.run.values())} ({counts(cache.run)}).",
           f"Всего с кэшем: {sum(total.values())} ({counts(total)}).",
           "Счёт вызовов - по вызовам `_call`; внутренние повторы клиента при сбое сети в счёт не входят.",
           f"PROMPT_VERSION: {PROMPT_VERSION}; MAX_BODY_WORDS: {MAX_BODY_WORDS}; "
           f"температуры: {', '.join(map(str, temps))}",
           "Конструктор не перезапускался." if skip_builder else "Конструктор включен.", "",
           "## Образцы голоса (как в r3)", ""]
    for sample in VOICE_SAMPLES:
        out.extend(["```text", sample, "```", ""])
    out.extend(["_Итог: дописывается вручную после вычитки._", ""])
    if limited:
        out.extend(["**лимит вызовов исчерпан**", ""])
    for item in items:
        key = item["key"]
        out.extend([f"## {item['title']} · {key} · {'RU' if item['russian'] else 'EN'}", ""])
        analysis = cache.entries.get(f"{key}|analysis|shared", {})
        if "analysis" in analysis:
            out.extend(["**Анализ:**", "", analysis_text(analysis["analysis"], lines_by_key[key]), ""])
        else:
            out.extend([analysis.get("error", "Анализ не выполнен."), ""])
        for temp in temps:
            entry = cache.entries.get(f"{key}|letter|{temp}|{PROMPT_VERSION}", {})
            attempts = entry.get("attempts", [])
            out.extend(["### Новое письмо (r4)", "", f"Температура: {temp}", ""])
            if attempts:
                final = attempts[-1]
                text = "\n".join(x for x in (final["subject"], final["body"]) if x)
                if final.get("telegram"):
                    text = f"{text}\nTelegram: {final['telegram']}".strip()
                out.extend(["```text", text, "```"])
                if final["failures"]:
                    out.append(f"**НЕ ПРОШЛО: {'; '.join(final['failures'])}**")
                inserted_lines = format_lines(profile, item["text"], item["russian"])
                out.append(f"Слов в основной части: {body_words(final['body'], inserted_lines)}")
                out.append(f"Попыток: {len(attempts)}.")
                for i, attempt in enumerate(attempts, 1):
                    failures = attempt["failures"][:]
                    if not failures and not attempt["judged"]:
                        failures.append("судья не выполнен")
                    out.append(f"- Попытка {i}: " + ("; ".join(failures) or "проверки пройдены"))
                hints = HINTS.findall(text)
                out.append("Подсказки для вычитки: " + (", ".join(hints) or "нет"))
            else:
                out.append("Не выполнено.")
            out.append("")
            out.extend(render_previous(cache, key, temp, "v4", "r3"))
            out.extend(render_previous(cache, key, temp, "v2", "r1"))
        builder = cache.entries.get(f"{key}|builder|shared", {})
        out.extend(["<details><summary>Конструктор (из первого прогона)</summary>", "", "```text",
                    builder.get("letter", "Пропущен." if skip_builder else "Не выполнено."),
                    "```", "", "</details>", "", "<details><summary>Вакансия</summary>", "",
                    item["text"][:1500], "", "</details>", ""])
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(default_root()))
    parser.add_argument("--profile", default="lead")
    parser.add_argument("--vacancies", default=",".join(KEYS))
    parser.add_argument("--temp", type=float, default=1.0)
    parser.add_argument("--temps")
    parser.add_argument("--max-calls", type=int, default=100)
    parser.add_argument("--cache", required=True)
    parser.add_argument("--fresh", action="store_true")
    parser.add_argument("--skip-builder", action="store_true")
    parser.add_argument("--out", default="letters-eval-23nov-74a-r4.md")
    args = parser.parse_args()
    keys = [key.strip() for key in args.vacancies.split(",") if key.strip()]
    if not keys or any(key not in KEYS for key in keys) or args.max_calls < 0:
        parser.error("invalid vacancies or max-calls")
    try:
        temps = [float(value.strip()) for value in args.temps.split(",")] if args.temps else [args.temp]
    except ValueError:
        parser.error("invalid temperatures")
    root = Path(args.root).resolve()
    install = load_install(root)
    profile = install.profiles[args.profile]
    cv_texts = [read_cv(str(path)) for path in sorted((root / "data" / "cv" / args.profile).glob("*.docx"))]
    all_cv = "\n".join(cv_texts)
    items = load_vacancies(root, keys)
    cvs = {}
    lines = {}
    for item in items:
        selected = [cv for cv in cv_texts if is_russian(cv) == item["russian"]] or cv_texts
        cvs[item["key"]] = "\n".join(selected)
        lines[item["key"]] = [line.strip() for line in cvs[item["key"]].splitlines() if line.strip()]
    cache = Cache(Path(args.cache), args.fresh, args.max_calls)
    gen = build_textgen(install.cfg.models, Settings(_env_file=str(root / ".env")), db=None, profiles=None)
    original = gen._call

    def counted(*call_args, **kwargs):
        cache.count()
        return original(*call_args, **kwargs)

    gen._call = counted
    model = install.cfg.models.generation
    voice = _ro_voice(install) if not args.skip_builder else {}
    limited = False
    try:
        for item in items:
            if not item["text"]:
                cache.entry(f"{item['key']}|analysis|shared")["error"] = "вакансия не найдена в БД"
                cache.save()
                continue
            key = item["key"]
            analysis = generate_analysis(cache, gen, model, item, lines[key])
            if "analysis" not in analysis:
                continue
            facts = profile_facts(profile, item["russian"])
            for temp in temps:
                generate_letter(cache, gen, model, item, analysis["analysis"], lines[key], cvs[key],
                                all_cv, facts, profile_company_names(profile), temp, profile)
            if not args.skip_builder:
                generate_builder(cache, gen, install, profile, voice, item, cv_texts)
    except CallLimit:
        limited = True
    out = Path(args.out)
    if not out.is_absolute():
        repo = Path(__file__).resolve().parent.parent
        out = repo / out if out.parts[0] == "docs" else repo / "docs" / out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(items, cache, model, temps, lines, limited, args.skip_builder, profile),
                   encoding="utf-8")
    cached_total = sum(sum(entry.get("calls", {}).values()) for entry in cache.entries.values())
    print(f"Report: {out}; calls: {sum(cache.run.values())}; total: {cached_total}; stages: {cache.run}".encode(
        "ascii", errors="backslashreplace").decode("ascii"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

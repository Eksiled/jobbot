"""#262: письмо-конструктор — вызовы нейросети (по краям) вокруг чистого `core/letter_build.py`.

Что сказать решает код (строки CV и их число по силе совпадения), нейросеть: (1) выделяет главные обязанности вакансии, привязывает к ним строки CV (одним вызовом) и оценивает силу
совпадения, (2) перефразирует ОДНУ строку в манере человека, (3) судья смысла сверяет абзац со своей строкой CV (новый факт, завышение
роли, подмена смысла), (4) для TG приводит название роли из поста к именительному падежу (слова только из поста). Вызов нейросети —
параметр `call(prompt, max_tokens, temperature) -> str`; `RuntimeError` вызова поднимается наверх (там фолбэк), сбой судьи ≠ «чисто»."""
from __future__ import annotations

import json
import logging
import random
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import NamedTuple

from core import letter_build as lb
from core import letter_phrases as lp
from core.config import LettersBuilderCfg

Call = Callable[[str, int, float], str]


@dataclass
class LetterResult:
    text: str
    evidence: int                    # принятых доказательств; 0 — «мало фактов»
    weak_cv: bool = False            # нет CV на языке письма: письмо по другому языку, проверка слабее
    report: dict = field(default_factory=dict)

    @property
    def low_facts(self) -> bool:
        return self.evidence == 0


def select_prompt(vacancy: str, title: str, facts: list[lb.Fact], specialty: str, chars: int, asks: list[str] | None = None, extras: tuple[str, ...] = ()) -> str:
    lines = "\n".join(f"{f.number}. {f.text}" for f in facts)
    ask_block = ("\nВакансия просит в отклике (номер. текст):\n" + "\n".join(f"{i}. {a}" for i, a in enumerate(asks, 1)) +
                 "\nДля каждого пункта request=true, если вакансия прямо просит включить, рассказать, приложить или указать что-то в отклике (опыт, зарплатные ожидания, портфолио, доступность и т. д.). Риторические вопросы, заголовки и инструкции, как откликнуться (например, «напишите в Telegram @hr»), — request=false. experience=true только для просьбы о собственном опыте кандидата или примерах его работы. Ничего не придумывай.\n") if asks else ""
    asks_template = ""
    if asks:
        ask_block += ('В письме уже есть строки: ' + ('; '.join(extras) or 'нет') +
                      '. Для каждой просьбы covered=true только если эти строки полностью отвечают на неё. '
                      'Просьбу об опыте раздели на отдельные вопросы, по одной части на каждый: parts: [{"part": "кратко, что спрашивают", "lines": [номера строк CV, прямо отвечающих на вопрос, лучшая первой]}]. Если в CV ответа нет, верни пустой список; используй только номера из списка CV, ничего не придумывай. '
                      'Для одного вопроса верни одну часть. Для остальных просьб верни lines=[].\n')
        asks_template = ', "asks": [{"ask": номер, "request": true или false, "experience": true или false, "covered": true или false, "parts": [{"part": "вопрос", "lines": [номера]}]}]'
    return (
        "Ты помогаешь кандидату выбрать из его резюме факты для отклика. Вакансия:\n"
        f"---\n{vacancy[:chars]}\n---\n\nСтроки резюме (номер. текст):\n{lines}\n\n"
        f"Специальность кандидата: {specialty}. Название вакансии: {title}.\n" + ask_block +
        "Шаг 1. Выдели из вакансии 3-5 ГЛАВНЫХ обязанностей или требований, то есть что человек будет делать на этой должности, "
        "по порядку важности (самая важная первой; короткая формулировка по тексту вакансии, ничего не придумывай). Обязанности берутся ТОЛЬКО из текста вакансии: "
        "строки резюме и специальность кандидата источником обязанностей быть не могут. Если в вакансии обязанностей и требований нет (одно название "
        "должности, компания, контакты), не выделяй их: верни \"duties\": [] и \"no_duties\": true, а в \"lines\" назови номера строк резюме, "
        "подходящих под название должности и специальность кандидата (лучшая первой).\n"
        "Шаг 2. Для каждой обязанности назови номера строк резюме, которые прямо её закрывают (лучшая строка первой; пустой список, "
        "если в резюме такого нет). Привязывай по смыслу к именно этой обязанности, а не по общим словам; одна и та же «универсальная» "
        "строка не должна закрывать все обязанности подряд, ищи для каждой обязанности свою. Строку, которая не закрывает ни одной "
        "обязанности (другая должность, другой тип работы, например найм технических специалистов для вакансии про управление проектом), "
        "в ответ НЕ включай, даже если она звучит сильно: лучше меньше, но по делу (допустимо вернуть пустые списки).\n"
        "Шаг 3. Оцени, насколько кандидат подходит вакансии по этим строкам: score от 0 до 100 (0 нет совпадения, 40 среднее, 70 высокое). "
        "Если вакансия на другую должность, чем специальность кандидата (смежную по функциям, а не ту же), оценивай строже и ставь "
        "adjacent=true; та же специальность (в том числе названная на другом языке) - false.\n"
        "Если две-три из выбранных строк говорят по сути об одном и том же (тот же опыт, другими словами), перечисли их номера группой. "
        "Ничего не придумывай, выбирай только по номерам.\n"
        'Ответ - ТОЛЬКО JSON без пояснений: {"duties": [{"duty": "обязанность", "lines": [номера строк]}], "no_duties": false, "score": число, '
        '"adjacent": true или false, "groups": [[номера одного смысла]]' + asks_template + '}; без обязанностей в вакансии: {"duties": [], "no_duties": true, "lines": [номера строк], ...' + asks_template + '}')


class Selection(NamedTuple):
    numbers: list[int]                 # строки CV, лучшие первыми
    score: float                       # сила совпадения 0..100
    adjacent: bool | None
    groups: list[list[int]]            # строки одного смысла
    duties: tuple[tuple[str, list[int]], ...] = ()      # обязанности вакансии по важности и номера закрывающих строк (порядок и отчёт)
    no_duties: bool = False            # в вакансии обязанностей нет: строки по названию роли, без привязки (#269)
    asks: tuple = ()  # index, request, experience, covered, ((part, lines), ...)
    asks_ok: bool = False


def _ints(values) -> list[int]:
    return [int(x) for x in values if not isinstance(x, bool) and (isinstance(x, int) or isinstance(x, float) and x.is_integer() or isinstance(x, str) and x.strip().lstrip("-").isdigit())] if isinstance(values, list) else []


_DUTY_PAIR = re.compile(r'"duty"\s*:\s*"((?:[^"\\]|\\.)*)"\s*,\s*"lines"\s*:\s*\[([^\]]*)\]')


def _salvage_select(text: str) -> Selection:
    """Ответ оборван или не разбирается как JSON (например, упёрся в лимит токенов): берём целые пары «обязанность + строки» и `score`/`adjacent`,
    если они успели прийти. Ничего целого нет — пусто (с WARN у вызывающего)."""
    no_duties = bool(re.search(r'"no_duties"\s*:\s*"?true"?', text))      # признак успел прийти (#269): обязанности не берём, строки плоским списком
    duties = () if no_duties else tuple((d.replace('\\"', '"').strip(), _ints(re.findall(r"-?\d+", nums))) for d, nums in _DUTY_PAIR.findall(text))
    flat = re.search(r'"lines"\s*:\s*\[([^\]]*)\]', text) if not duties else None
    numbers = [n for _, lines in duties for n in lines] or (_ints(re.findall(r"-?\d+", flat.group(1))) if flat else [])
    score = re.search(r'"score"\s*:\s*(\d+(?:\.\d+)?)', text)
    adj = re.search(r'"adjacent"\s*:\s*(true|false)', text)
    return Selection(numbers, float(score.group(1)) if score else 0.0, (adj.group(1) == "true") if adj else None, [], duties, no_duties)


def parse_select(reply: str, ask_count: int = 0) -> Selection:
    """Ответ выбора строк. Новый формат — `duties: [{duty, lines}]`; старый (`lines` плоским списком) разбирается как раньше, без привязки.
    Оборванный или битый JSON — разбор по частям (`_salvage_select`) с WARN: сбой ≠ вердикт «ничего не подходит». Нет и частей — пусто
    (сила 0: письмо «мало фактов»)."""
    log = logging.getLogger("jobbot")
    text = reply or ""
    start = text.find("{")
    if start < 0:
        return Selection([], 0.0, None, [])
    m = re.search(r"\{.*\}", text, re.DOTALL)
    try:
        if not m:
            raise ValueError("нет закрывающей скобки")
        data = json.loads(m.group())
        raw = data.get("duties")
        duties = tuple((str(d.get("duty", "")).strip(), _ints(d.get("lines"))) for d in raw if isinstance(d, dict)) if isinstance(raw, list) else ()
        duties = tuple((d, lines) for d, lines in duties if d)
        flag = data.get("no_duties")
        # признак от модели (true или "true") либо список duties есть, но пуст/безымянный; старый формат (плоский lines, ключа duties нет) — не он (#269)
        no_duties = flag is True or (isinstance(flag, str) and flag.strip().lower() == "true") or (isinstance(raw, list) and not duties)
        if no_duties:
            duties = ()      # обязанности не из текста вакансии не принимаем
        flat = _ints(data.get("lines"))
        numbers = flat or [n for _, lines in duties for n in lines]
        adjacent = data.get("adjacent")
        groups = [_ints(g) for g in data.get("groups", []) if isinstance(g, list)]
        raw_asks = data.get("asks")
        asks = []
        seen_asks, duplicate_asks = set(), set()
        def boolean(value):
            if isinstance(value, bool):
                return value
            if isinstance(value, str) and value.strip().lower() in ("true", "false"):
                return value.strip().lower() == "true"
            return None
        for item in raw_asks if isinstance(raw_asks, list) else []:
            if not isinstance(item, dict):
                continue
            index = item.get("ask")
            if isinstance(index, str) and index.isdigit():
                index = int(index)
            if isinstance(index, int) and not isinstance(index, bool) and 1 <= index <= ask_count:
                if index in seen_asks:
                    duplicate_asks.add(index)
                seen_asks.add(index)
            request, experience = boolean(item.get("request")), boolean(item.get("experience"))
            raw_parts = item.get("parts")
            if isinstance(raw_parts, list) and raw_parts:
                valid = all(isinstance(p, dict) and isinstance(p.get("lines"), list)
                            and (not experience or len(raw_parts) == 1 or
                                 isinstance(p.get("part"), str) and bool(p["part"].strip())) for p in raw_parts)
                parts = tuple((str(p.get("part") or ""), tuple(_ints(p["lines"]))) for p in raw_parts) if valid else ()
            else:
                valid = isinstance(item.get("lines"), list)
                parts = (("", tuple(_ints(item["lines"]))),) if valid else ()
            if (isinstance(index, int) and not isinstance(index, bool) and 1 <= index <= ask_count
                    and request is not None and experience is not None and valid
                    and not any(a[0] == index for a in asks)):
                if not experience:
                    parts = tuple((part, ()) for part, _ in parts)
                asks.append((index, request, experience, boolean(item.get("covered")) is True, parts))
        asks = [item for item in asks if item[0] not in duplicate_asks]
        asks.sort(key=lambda item: item[0])
        return Selection(numbers, float(data.get("score", 0)), adjacent if isinstance(adjacent, bool) else None, groups, duties, no_duties, tuple(asks), len(asks) == ask_count)
    except (ValueError, TypeError, AttributeError):
        sel = _salvage_select(text[start:])
        log.warning("[letter_gen] ответ выбора строк не разобран целиком (оборван или битый JSON); взято по частям: строк %d, обязанностей %d",
                    len(sel.numbers), len(sel.duties))
        return sel


def paraphrase_prompt(fact: lb.Fact, russian: bool, manner: str, problems: list[str], whole: tuple[int, int] | None = None) -> str:
    """`whole` = (фраз, элементов перечня) — #270, в письме один факт: передать строку целиком, перечень не сокращать до 2–3."""
    lang = "на русском" if russian else "in English"
    if whole is not None:
        shape = (f"Расскажи ОДИН факт из резюме {lang} так, как человек рассказывает про себя рекрутёру: СТРОКУ ЦЕЛИКОМ, разговорно, своими словами, "
                 f"не больше {whole[0]} фраз. Передай все её части и все элементы перечня, если они укладываются в эти фразы: ничего не сокращай и не обобщай.\n")
        intro = "Не копируй обороты резюме (никакого канцелярита вроде «приоритизация с учётом ценности»): скажи, что ты делал, простыми словами.\n"
        listing = f"- Перечисляй все элементы перечня из факта, до {whole[1]}; не сокращай перечень до 2-3 главных.\n"
    else:
        shape = f"Расскажи ОДИН факт из резюме {lang} так, как человек рассказывает про себя рекрутёру: 1–2 КОРОТКИЕ фразы, разговорно, своими словами.\n"
        intro = ("Не пересказывай строку резюме перечнем и не копируй её обороты (никакого канцелярита вроде «приоритизация с учётом ценности»): "
                 "скажи, что ты делал, простыми словами.\n")
        listing = "- Сохрани все элементы каждого перечисления в факте: ничего не опускай и не заменяй.\n"
    retry = (f"\nПрошлая попытка не прошла проверку: {'; '.join(problems)}. Исправь именно это.\n" if problems else "")
    return (
        shape + intro + ("Из факта удалены числа: перескажи грамматически, не восстанавливай и не придумывай количества, включая «несколько» и «много».\n" if fact.stripped else "") +
        f"ФАКТ ИЗ РЕЗЮМЕ: {fact.text}\n\n"
        "Жёсткие правила:\n"
        "- Говори ТОЛЬКО то, что прямо есть в этом факте. Ничего не добавляй от себя: никаких оценок и усилителей "
        "(быстро, успешно, эффективно, стабильно, в сжатые сроки, без потери темпа, directly и т.п.), никаких выводов и мотивов.\n"
        "- Никаких новых названий, должностей, отраслей, компаний, инструментов.\n"
        "- Не связывай факт с вакансией и не упоминай вакансию, компанию-адресата и её сферу.\n"
        "- Без цифр и чисел словом (ни сроков, ни количества, ни процентов).\n"
        "- Все глаголы в прошедшем времени (даже если факт про текущую работу).\n"
        + listing +
        "- Не начинай фразы со слов «Ещё», «Также», «Also», не используй их связкой между фразами.\n"
        "- Термины и обороты резюме, непонятные без контекста или переведённые дословно (например «аудит как есть» из AS-IS), "
        "перескажи простыми словами на языке письма или опусти.\n"
        "- Не добавляй «сам», «самостоятельно», «лично», «myself», «on my own» и подобное, если этих слов нет в факте: роль не усиливай.\n"
        "- Без тире любого вида, без двоеточий, без противопоставления «не X, а Y», без пафоса.\n"
        "- Без приветствия, без обращения, без заключения. Только сам абзац.\n"
        "- Манера ниже определяет длину фраз и степень неформальности: следуй ей реально, она важнее гладкости.\n"
        f"{retry}\n{manner}\n\nОтвет: только текст абзаца.")


def judge_prompt(source: str, paragraph: str) -> str:
    return (
        "Ты проверяешь один абзац сопроводительного письма на точность. Есть ТОЛЬКО два текста.\n"
        f"ИСХОДНАЯ СТРОКА РЕЗЮМЕ: {source}\n"
        f"АБЗАЦ ПИСЬМА: {paragraph}\n\n"
        "Ищи ТОЛЬКО три класса расхождений:\n"
        "1) НОВЫЙ ФАКТ: абзац называет то, чего нет в строке: домен, задачу, инструмент, роль, результат, обязанность, мотив "
        "(«следил, чтобы все были в курсе», «работал в финтехе», когда в строке этого нет).\n"
        "2) ЗАВЫШЕНИЕ: роль, уровень или ответственность выше, чем в строке («координировал» → «руководил/вёл команду», участие → "
        "единоличное владение, «помогал» → «отвечал»).\n"
        "Улучшение или доработка существующего НЕ равно созданию с нуля: «доработал / улучшал / развивал» → «сделал / создал / построил» это "
        "класс 2 (завышение). «внедрил → сделал» не завышение.\n"
        "3) ПОДМЕНА или ПЕРЕВОРОТ СМЫСЛА: тот же набор слов, но другой смысл («со стороны соискателя» → «со стороны разработки», "
        "«closed vacancies in the trading segment» → «closed the trading segment»).\n"
        "Замена этапа или итога процесса на другой («до выхода кандидата» → «до оффера», «закрыл вакансию» → «вёл поиск») это класс 3 (подмена смысла).\n"
        "Пример 3б: строка «закрывал вакансии ML/DL» → абзац «вёл ML/DL» это класс 3 (занимался подбором или обслуживал такие задачи, "
        "а не руководил направлением).\n"
        "НЕ считай расхождением: синонимы глаголов без смены уровня («внедрил / сделал / занимался / запустил»), перефраз другими словами, "
        "пропуск деталей (абзац короче строки), смена порядка слов, расшифровка слова из той же строки без смены смысла "
        "(«нанимающие» → «те, кто нанимает»). Такое в issues НЕ пиши.\n"
        'Ответ - ТОЛЬКО JSON: {"ok": true или false, "issues": [{"class": 1 или 2 или 3, "text": "коротко, что именно", '
        '"is_discrepancy": true или false}]}. is_discrepancy=true только если это именно расхождение одного из трёх классов; '
        "при ok=true issues пустой.")


def title_prompt(vacancy: str) -> str:
    return (f"Вот пост с вакансией:\n---\n{vacancy[:3000]}\n---\n"
            "Назови название должности/роли, на которую ищут человека, в именительном падеже (как название вакансии). Бери только слова "
            "из поста, ничего не добавляй, не заменяй и не переводи; меняй только падеж и число. Если названия роли в посте нет, "
            "верни пустую строку.\n"
            'Ответ - ТОЛЬКО JSON: {"title": "..."}')


def extract_title(call: Call, vacancy: str, max_tokens: int) -> str:
    """Название роли из поста TG: нейросеть выдаёт, код принимает только слова из текста вакансии. Сбой ≠ вердикт: пусто → «на вашу вакансию»."""
    try:
        m = re.search(r"\{.*\}", call(title_prompt(vacancy), max_tokens, 0.0) or "", re.DOTALL)
        return lb.verified_title(str(json.loads(m.group()).get("title", "")), vacancy) if m else ""
    except RuntimeError:
        raise
    except (ValueError, AttributeError):
        return ""


def make_judge(call: Call, max_tokens: int) -> Callable[[lb.Fact, str], list[str] | None]:
    def judge(fact: lb.Fact, paragraph: str):
        try:
            return lb.parse_judge(call(judge_prompt(fact.text, paragraph), max_tokens, 0.0))
        except Exception as exc:  # noqa: BLE001 — сбой вызова ≠ «чисто»: абзац не подтверждён и выбрасывается
            logging.getLogger("jobbot").warning("[letter_gen] судья смысла не ответил (%s); абзац строки %s выбрасывается", type(exc).__name__, fact.number)
            return None
    return judge


def generate(*, call: Call, cfg: LettersBuilderCfg, name: str, headline: str, cv_texts: list[str], vacancy_text: str, title: str,
             russian: bool, manner: str, today: date, rng: random.Random, mask: Callable[[str], str],
             leaks: Callable[[str], list[str]], extras: list[str] | None = None, recruiter_name: str = "",
             title_from_post: bool = False, strip_names: Callable[[str], str] | None = None,
             finalize: Callable[[str], str] | None = None, length: str | None = None, voice: dict | None = None,
             match_score: int | float | None = None) -> LetterResult:
    """Письмо из блоков. `title` — название вакансии (HH: заголовок); `title_from_post` (TG) — название берётся из поста нейросетью с проверкой
    кодом. `match_score` (0..100) — общий мэтч бота из карточки: если передан, число фактов считается по нему (`strength_steps`), иначе — по оценке
    конструктора при выборе строк. `mask`/`leaks` обязательны (без них правило «названий компаний в письме нет» молча отключилось бы). Нет CV вообще — письмо без доказательств (`low_facts`); нет CV на языке письма — по другому языку, `weak_cv`."""
    log = logging.getLogger("jobbot")
    bcfg = lp.apply_sets(lb.BuilderConfig.from_mapping(cfg.model_dump()), voice)      # наборы установки (правки человека) поверх конфига
    cv = lb.cv_for_language(cv_texts, russian)
    weak = cv is None and bool(cv_texts)
    if cv is None:
        cv = cv_texts[0] if cv_texts else ""
    if weak:
        log.warning("[letter_gen] нет CV на языке письма (%s): письмо по другому языку, проверка слабее", "ru" if russian else "en")
    if not cv:
        log.warning("[letter_gen] у профиля нет CV: письмо без доказательств")
    facts = lb.cv_facts(cv, bcfg.min_fact_words, bcfg.excluded_labels, bcfg.summary_patterns, bcfg.numeric_result_patterns) if cv else []
    asks = lb.ask_candidates(vacancy_text, bcfg.ask_markers, bcfg.ask_max, bcfg.ask_max_chars)
    specialty = lb.specialty_label(headline)
    if strip_names is not None and leaks(specialty):      # «Recruiter at Acme»: названия компаний в письме нет
        specialty = lb.clean_specialty(strip_names(specialty))
    if title_from_post:
        title = extract_title(call, vacancy_text, cfg.title_max_tokens)
    sel = Selection([], 0.0, None, [])
    if facts:
        shown = [lb.Fact(f.number, mask(f.text)) for f in facts]      # названий работодателей нет и в выборе строк
        reply = call(select_prompt(vacancy_text, title or "не указано", shown, specialty, cfg.select_vacancy_chars, asks, tuple(extras or ())), cfg.select_max_tokens, 0.0)
        sel = parse_select(reply, len(asks))
    if asks and not sel.asks_ok:
        log.warning("[letter_gen] запросы вакансии не проверены: ответ выбора не содержит корректный список asks или выбор пропущен")
    numbers, score, adjacent = sel.numbers, sel.score, sel.adjacent
    clean_headline = strip_names(headline) if strip_names is not None else headline
    duties, specialty_flags = lb.specialty_first(sel.duties, clean_headline, bcfg.generic_role_words, bcfg.repeat_stop_stems)
    known = {f.number: f for f in facts}
    answers = [[known[n] for n in lines if n in known] for _, request, experience, covered, parts in sel.asks
               if request and experience and not (covered and extras) for _, lines in parts]
    evidence = lb.rank_evidence(numbers, facts, groups=sel.groups, duties=[lines for _, lines in duties])
    from_match = match_score is not None and not isinstance(match_score, bool)
    basis = max(0.0, min(100.0, float(match_score))) if from_match else score      # решение 1а (#264): общий мэтч бота главнее оценки конструктора; зажат в 0..100
    want = min(lb.evidence_count(basis, bcfg.strength_steps), lb.evidence_cap(length, bcfg))      # длина манеры = потолок (решение 22)

    single = want == 1 and lb.evidence_cap(length, bcfg) > 1 and bcfg.single_whole_line      # #270: 1 факт из-за слабого мэтча (не из-за короткой манеры) — абзац подлиннее
    whole = (bcfg.single_max_sentences, bcfg.single_max_list_items) if single else None

    def paraphrase(fact: lb.Fact, problems: list[str]) -> str:
        return call(paraphrase_prompt(fact, russian, manner, problems, whole), cfg.paraphrase_max_tokens, 0.5)

    letter, report = lb.build_letter(
        russian=russian, name=name, headline=headline, cv_text=cv, vacancy_text=vacancy_text, vacancy_title=title,
        paraphrase=paraphrase, evidence=evidence, today=today, cfg=bcfg, rng=rng, recruiter_name=recruiter_name, adjacent=adjacent, specialty=specialty, finalize=finalize,
        want=want, title=title, judge=make_judge(call, cfg.judge_max_tokens), mask=mask, leaks=leaks, extras=extras or (), single=single, answers=answers, groups=sel.groups)
    accepted = {p["answer_group"] for p in report["paragraphs"] if p["ok"] and p.get("answer")}
    ask_report = []
    group_index = 0
    for i, request, experience, covered, parts in sel.asks:
        covered = covered and bool(extras)
        part_report = []
        for part, lines in parts:
            active = request and experience and not covered
            part_report.append({"part": part, "lines": [n for n in lines if n in known], "answered": covered or (active and group_index in accepted)})
            if active:
                group_index += 1
        ask_report.append({"text": asks[i - 1], "request": request, "experience": experience, "covered": covered,
                           "lines": [n for p in part_report for n in p["lines"]], "parts": part_report,
                           "answered": covered or (experience and bool(part_report) and all(p["answered"] for p in part_report))})
    unanswered = [a["text"] + (" — " + p["part"] if a["experience"] and len(a["parts"]) > 1 else "")
                  for a in ask_report if a["request"] and not a["covered"]
                  for p in (a["parts"] if a["experience"] else [{"answered": False}]) if not p["answered"]]
    checked = {item[0] for item in sel.asks}
    report.update({"asks": ask_report, "asks_unchecked": [a for i, a in enumerate(asks, 1) if i not in checked], "unanswered": unanswered, "score": score, "count_score": basis, "count_score_source": "match" if from_match else "builder", "named": numbers, "selected": [f.number for f in evidence], "duties": [{"duty": d, "lines": lines, **({"specialty": True} if flag else {})} for (d, lines), flag in zip(duties, specialty_flags, strict=True)], "no_duties": sel.no_duties, "want": want, "queue": [(f.number, mask(f.text)) for f in evidence], "title": title})
    return LetterResult(text=letter, evidence=report["evidence"], weak_cv=weak, report=report)

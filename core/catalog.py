"""Каталог каналов: жанровый детектор «это вакансия» + качество канала.

Чистые функции (без сети/БД/LLM) — тестируемо, по дисциплине проекта.

ОТЛИЧИЕ ОТ `part_tg_monitor/channel_value.py`: тот оценивает канал под ОДИН профиль
(HR-релевантность конкретного пользователя). Здесь — ЖАНРОВАЯ оценка, независимая от
направления: «постит ли канал вакансии вообще». Нужна для каталога по ВСЕМ направлениям
(HR/PM/dev/marketing…), из которого при онборде выдаётся выборка под профиль.

Почему это отдельная ось (замер 05.11): discovery оценивал кандидата только по HR и
ставил `tier=skip` — так были выброшены 212 job-каналов других направлений
(@blockchain_vacancies и т.п.). Жанровая оценка их сохраняет, а направление проставляется
отдельным шагом по постам канала.
"""
from __future__ import annotations

import math
import re
from collections import Counter

from part_tg_monitor.filtering import _kw_hit, kw_pattern

# Маркеры жанра «объявление о работе». НЕ привязаны к профессии.
# Делятся на две группы, потому что это разные по силе сигналы.

# Заголовочные: прямо называют пост вакансией.
JOB_MARKERS_HEAD: tuple[str, ...] = (
    # RU
    "вакансия", "вакансии", "вакансию", "ищем", "требуется", "в поиске",
    "набираем", "открыта позиция", "трудоустройство", "подработка",
    # EN
    "vacancy", "hiring", "we are hiring", "now hiring", "job opening",
    "open position", "open role", "join our team", "we're looking for",
)

# Структурные: встречаются в ТЕЛЕ вакансии и почти не встречаются вне его.
# Ловят вакансию даже когда слова «вакансия» в посте нет.
JOB_MARKERS_BODY: tuple[str, ...] = (
    # RU
    "обязанности", "требования", "мы предлагаем", "условия работы",
    "график работы", "опыт работы", "зарплата", "оклад", "занятость",
    "резюме", "откликнуться", "полная занятость", "частичная занятость",
    # EN
    "responsibilities", "requirements", "we offer", "benefits",
    "full-time", "part-time", "salary", "apply now", "send your cv",
    "what you will do", "qualifications",
)

# Явный анти-жанр: пост ПРО работу/рынок, а не предложение работы.
# Держим узким и точным (класс A: по границе слова, не подстрокой).
NOT_JOB_MARKERS: tuple[str, ...] = (
    "ищу работу", "ищу вакансию", "резюме соискателя", "хочу порекомендовать",
    "рекомендую специалиста", "looking for a job", "open to work",
)


def job_signal(text: str) -> int:
    """Сколько РАЗНЫХ жанровых маркеров найдено в посте (заголовочные + структурные).

    Считаем именно разные маркеры, а не вхождения: одно слово «job» в крипто-посте
    не делает его вакансией, а «обязанности» + «зарплата» + «требования» — делает.
    """
    if not text:
        return 0
    matches = []
    for kw in JOB_MARKERS_HEAD + JOB_MARKERS_BODY:
        matches.extend((m.start(), m.end(), kw) for m in kw_pattern(kw).finditer(text))
    # Предпочитаем длинную фразу вложенному слову; повтор маркера не добавляет балл.
    matches = [match for match in matches if not any(
        other[2] != match[2] and other[0] <= match[0] and other[1] >= match[1]
        and (other[0], other[1]) != (match[0], match[1]) for other in matches)]
    selected = []
    markers = set()
    for start, end, kw in sorted(matches, key=lambda m: (-(m[1] - m[0]), m[0])):
        if kw not in markers and all(end <= a or start >= b for a, b in selected):
            selected.append((start, end))
            markers.add(kw)
    return len(markers)


def looks_like_job_post(text: str, *, min_signals: int = 2) -> bool:
    """Пост похож на объявление о работе.

    Порог 2 маркера НАМЕРЕННО: одиночный маркер даёт много ложных (слово «job» в
    названии крипто-проекта, «ищем» в посте про поиск багов). Два независимых
    маркера почти всегда означают вакансию.

    Анти-жанр («ищу работу», «хочу порекомендовать специалиста») отсекается сразу:
    это соискатель или рекомендация, а не предложение работы — такой пост в наш
    пайплайн не нужен и канал по нему оценивать нельзя.
    """
    if not text:
        return False
    if any(_kw_hit(text, kw) for kw in NOT_JOB_MARKERS):
        return False
    return job_signal(text) >= min_signals


def normalize_post(text: str) -> str:
    """Стабильный ключ шаблона: одинаковые копии должны сводиться к одному тексту."""
    text = re.sub(r"(?:https?://|www\.)\S+", " ", text.lower())
    text = re.sub(r"(?:https?://)?(?:t|telegram)\.me/\S+", " ", text)
    text = re.sub(r"@\w+", " ", text)
    text = re.sub(r"[^\w\s]+", " ", text)
    words = (word for word in text.split() if not word.isdecimal())
    return " ".join(words)[:400].strip()


def broadcast_texts(channel_posts: dict[str, list[str]], *, min_channels: int = 3) -> set[str]:
    """Тексты вакансий, встречающиеся не менее чем в min_channels разных каналах."""
    counts: Counter[str] = Counter()
    for posts in channel_posts.values():
        normalized = {normalize_post(post) for post in posts}
        counts.update(normalized - {""})
    return {text for text, count in counts.items() if count >= min_channels}


def channel_spam_share(posts: list[str], broadcast_set: set[str]) -> float:
    """Доля вакансий канала, входящих в набор массовых рассылок."""
    if not posts:
        return 0.0
    return sum(1 for post in posts if normalize_post(post) in broadcast_set) / len(posts)


def job_rate(posts: list[str], *, min_signals: int = 2) -> float:
    """Доля постов канала, похожих на вакансию (0..1). Пустой список → 0."""
    if not posts:
        return 0.0
    hits = sum(1 for p in posts if looks_like_job_post(p, min_signals=min_signals))
    return hits / len(posts)


def confidence(posts_seen: int, *, full_at: int = 10) -> float:
    """Насколько можно доверять оценке канала (0..1) при данном числе виденных постов.

    Канал, попавший в выдачу ОДНИМ постом, не даёт основания судить о нём: 1/1 = 100%
    job_rate выглядит идеально, но это шум. Линейно растёт до `full_at` постов.
    """
    if posts_seen <= 0:
        return 0.0
    return min(1.0, posts_seen / max(1, full_at))


def channel_quality(*, job_posts: int, posts_seen: int, avg_views: float | None,
                    posts_per_day: float | None, subscribers: int | None = None,
                    is_chat: bool = False,
                    job_full: int = 50, views_full: int = 20000,
                    subs_full: int = 50000, activity_full: float = 3.0) -> float:
    """Качество канала как ИСТОЧНИКА ВАКАНСИЙ, 0..100. Направление не учитывается.

    Состав: жанровость (0..55) + размер (0..25) + активность (0..20), всё взвешено
    на `confidence` (доверие к размеру выборки).

    ЖАНРОВОСТЬ = 75% объём + 25% чистота. Объём важнее НАМЕРЕННО — это урок
    «ценность-за-хит, а не плотность»: канал с 44 вакансиями из 117 постов полезнее
    чата с 15 из 15, потому что шум мы отфильтруем сами, а вакансии взять больше
    неоткуда. Объём по ЛОГ-шкале: разница 2→10 постов значит много, 40→50 — мало.

    Размер: подписчики надёжнее просмотров (у TGStat views есть лишь у ~7% постов),
    поэтому при наличии `subscribers` они и используются, иначе фолбэк на avg_views.

    ЧАТЫ штрафуются (×0.6): в группе постит кто угодно, там переписка, спам и дубли —
    как источник мониторинга он систематически хуже канала.

    ГЕЙТ: нет job-постов → 0, сколько бы ни было размера и активности. Иначе в каталог
    полезут крупные новостники — ровно та ошибка, которую `value_score` уже ловил гейтом.
    """
    if job_posts <= 0:
        return 0.0

    # Clamp сверху НУЖЕН: job_posts и posts_seen приходят из разных источников
    # (в ветке discovery это relevant_posts и screened_posts), их согласованность
    # ничем не гарантирована. Без clamp rate>1 выносит genre_pts за потолок 55
    # и ломает шкалу 0..100.
    rate = min(1.0, job_posts / max(1, posts_seen))
    volume = math.log10(1 + job_posts) / math.log10(1 + max(1, job_full))
    genre_pts = 55.0 * (0.75 * min(1.0, volume) + 0.25 * rate)

    size_pts = 0.0
    if isinstance(subscribers, (int, float)) and math.isfinite(subscribers) and subscribers > 0:
        size_pts = 25.0 * max(0.0, min(1.0, math.log10(subscribers) / math.log10(max(10, subs_full))))
    elif isinstance(avg_views, (int, float)) and math.isfinite(avg_views) and avg_views > 0:
        size_pts = 25.0 * max(0.0, min(1.0, math.log10(avg_views) / math.log10(max(10, views_full))))

    act_pts = 0.0
    if posts_per_day and posts_per_day > 0:
        act_pts = 20.0 * min(1.0, posts_per_day / max(0.1, activity_full))

    score = (genre_pts + size_pts + act_pts) * confidence(posts_seen)
    if is_chat:
        score *= 0.6
    return round(score, 1)


# Признаки job-канала в ИМЕНИ/НАЗВАНИИ. Слабый сигнал: используется не для оценки,
# а для приоритета — какие каналы без текстов стоит дочитать первыми.
NAME_JOB_HINTS: tuple[str, ...] = (
    "job", "jobs", "vacancy", "vacancies", "hiring", "career", "careers",
    "work", "hr", "recruit", "вакан", "работа", "карьер", "рекрут", "подбор",
)


def name_suggests_job(username: str | None, title: str | None) -> bool:
    """Похоже ли по имени/названию, что канал про работу.

    НЕ оценка качества — канал так не принимают и не отвергают. Нужно для каналов,
    чьих постов у нас нет (пришли из discovery без текстов): такие нельзя оценить
    жанрово, но можно поставить в очередь на дочитывание первыми. Реальный случай:
    212 каналов вроде @blockchain_vacancies, отброшенных как нерелевантные HR.
    """
    hay = f"{username or ''} {title or ''}"
    return any(_kw_hit(hay, kw) for kw in NAME_JOB_HINTS)


def catalog_tier(score: float, *, shortlist_min: float = 35.0,
                 keep_min: float = 12.0, spam_share: float = 0.0,
                 spam_cutoff: float = 0.5) -> str:
    """score → 'shortlist' (кандидат на подписку) / 'keep' (в каталоге) / 'drop'.

    'keep' существует НАМЕРЕННО: канал другого направления или со слабой выборкой
    держим в каталоге (он пригодится другому профилю или дозреет, когда увидим больше
    его постов), но в список на подписку не предлагаем.
    """
    if score >= shortlist_min and spam_share < spam_cutoff:
        return "shortlist"
    if score >= keep_min:
        return "keep"
    return "drop"

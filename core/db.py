"""SQLite-хранилище. Чистый sqlite3 (для одного пользователя локально достаточно).

Таблицы:
  tg_vacancies    — Часть 1 (мониторинг) + поля аутрича Части 3
  hh_applications — Часть 2 (HH)
  linkedin_actions— Часть 4 (LinkedIn)
  action_log      — журнал ВСЕХ действий (что/когда/куда/результат/текст)
  llm_cache       — кэш ответов LLM (чтобы не гонять одно и то же)

Идемпотентность — через UNIQUE-индексы (дедуп по платформенному id).
Время хранится в ISO-8601 UTC. Границы «сегодня» считает вызывающий код
(с учётом таймзоны из конфига) и передаёт как since_iso.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from difflib import SequenceMatcher
from functools import wraps
from pathlib import Path
from threading import RLock
from typing import Any

EXISTING_SUBS_SET = 'existing_subs'

SCHEMA: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS tg_vacancies (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        source_channel    TEXT NOT NULL,
        message_id        INTEGER NOT NULL,
        text              TEXT,
        content_hash      TEXT,                 -- хэш нормализованного текста (дедуп репостов)
        matched_keywords  TEXT,
        relevance         TEXT,                 -- relevant / rejected / maybe / error
        recruiter_contact TEXT,
        apply_method      TEXT,                 -- telegram/email/hh/linkedin/site/none
        apply_url         TEXT,                 -- ссылка/почта для отклика (если не telegram)
        status            TEXT NOT NULL DEFAULT 'new',  -- new / digested / processed / failed
        outreach_text     TEXT,
        outreach_status   TEXT,                 -- pending / sent / skipped / no_contact
        outreach_sent_at  TEXT,
        created_at        TEXT NOT NULL
    )
    """,
    """CREATE TABLE IF NOT EXISTS board_vacancies (
        id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, ext_id TEXT NOT NULL,
        title TEXT, company TEXT, locations TEXT, url TEXT, posted_at TEXT, salary TEXT,
        description TEXT, norm_key TEXT, geo_unknown INTEGER NOT NULL DEFAULT 0, reason TEXT,
        status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, llm_errors INTEGER NOT NULL DEFAULT 0,
        match_scores TEXT, best_key TEXT, best_score INTEGER, analysis_info TEXT, delivered_at TEXT,
        outcome TEXT, outcome_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE(source, ext_id))""",
    """CREATE TABLE IF NOT EXISTS linkedin_vacancies (
        id INTEGER PRIMARY KEY AUTOINCREMENT, linkedin_id TEXT NOT NULL UNIQUE,
        title TEXT, company TEXT, company_slug TEXT, location TEXT, url TEXT, posted_at TEXT,
        salary TEXT, detail_salary TEXT, work_format TEXT, norm_key TEXT, status TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0, llm_errors INTEGER NOT NULL DEFAULT 0,
        match_scores TEXT, best_key TEXT, best_score INTEGER, analysis_info TEXT,
        delivered_at TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS habr_vacancies (
        id INTEGER PRIMARY KEY AUTOINCREMENT, habr_id TEXT NOT NULL UNIQUE,
        title TEXT, company TEXT, url TEXT, divisions TEXT, grade TEXT, salary TEXT,
        predicted_salary TEXT, skills TEXT, locations TEXT, remote INTEGER,
        published_at TEXT, norm_key TEXT, status TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0, llm_errors INTEGER NOT NULL DEFAULT 0, match_scores TEXT, best_key TEXT,
        best_score INTEGER, analysis_info TEXT, delivered_at TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS tg_threads (
        id INTEGER PRIMARY KEY AUTOINCREMENT, peer_id INTEGER NOT NULL, username TEXT,
        vacancy_id INTEGER NOT NULL, first_out_msg_id INTEGER, first_out_at TEXT,
        last_in_msg_id INTEGER, last_in_at TEXT, last_class TEXT, classified_at TEXT,
        created_at TEXT NOT NULL, UNIQUE(peer_id, vacancy_id))""",
    """
    CREATE TABLE IF NOT EXISTS hh_applications (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,
        vacancy_id   TEXT NOT NULL UNIQUE,      -- id вакансии на HH
        title        TEXT,
        company      TEXT,
        url          TEXT,
        cover_letter TEXT,
        status       TEXT NOT NULL DEFAULT 'found',  -- found/drafted/sent/skipped/failed
        skip_reason  TEXT,
        sent_at      TEXT,
        created_at   TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS linkedin_actions (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        target_id   TEXT,                       -- urn/id профиля или вакансии
        kind        TEXT NOT NULL,              -- connect / message / easy_apply
        text        TEXT,
        status      TEXT NOT NULL DEFAULT 'drafted',  -- drafted/sent/skipped/failed
        skip_reason TEXT,
        sent_at     TEXT,
        created_at  TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_li_action ON linkedin_actions(kind, target_id)",
    """
    CREATE TABLE IF NOT EXISTS action_log (
        id      INTEGER PRIMARY KEY AUTOINCREMENT,
        ts      TEXT NOT NULL,
        module  TEXT,                           -- tg_monitor/hh/tg_outreach/linkedin/core
        action  TEXT,
        target  TEXT,
        result  TEXT,                           -- ok / error / skipped / ...
        detail  TEXT                            -- отправленный текст / ошибка / json
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_action_log_ts ON action_log(ts)",
    # ускоряют воронку /metrics (COUNT с фильтром по created_at)
    "CREATE INDEX IF NOT EXISTS ix_tg_created ON tg_vacancies(created_at)",
    "CREATE INDEX IF NOT EXISTS ix_hh_created ON hh_applications(created_at)",
    """
    CREATE TABLE IF NOT EXISTS llm_cache (
        key        TEXT PRIMARY KEY,
        kind       TEXT,
        response   TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS discovered_channels (
        id             INTEGER PRIMARY KEY AUTOINCREMENT,
        username       TEXT NOT NULL UNIQUE,   -- без @, в нижнем регистре
        title          TEXT,
        subscribers    INTEGER,
        source         TEXT,                   -- snowball / tgstat / manual
        status         TEXT NOT NULL DEFAULT 'candidate',
                       -- candidate / screened / approved / rejected / added / invalid
        screened_posts INTEGER DEFAULT 0,
        relevant_posts INTEGER DEFAULT 0,
        relevance_rate REAL DEFAULT 0,
        seen_in        TEXT,                   -- где впервые встретили
        first_seen     TEXT NOT NULL,
        screened_at    TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS metrics_daily (
        date       TEXT PRIMARY KEY,           -- локальная дата YYYY-MM-DD
        version    TEXT,                       -- версия/итерация кода на этот день
        data       TEXT NOT NULL,              -- JSON воронки за день
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS kv (
        key        TEXT PRIMARY KEY,           -- мелкое durable-состояние (напр. tg_last_seen)
        value      TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    # Дедуп HH-вакансий, раскатанных по регионам (канон-ключ компания+тайтл, окно N дней).
    """CREATE TABLE IF NOT EXISTS hh_canonical_delivered (
        key TEXT PRIMARY KEY, delivered_at TEXT NOT NULL
    )""",
    # Каталог каналов: ЖАНРОВАЯ оценка («постит ли вакансии вообще»), независимая от
    # направления и от профиля пользователя. Отдельно от discovered_channels, который
    # оценивает кандидата под ОДИН профиль (HR) и потому выбрасывал job-каналы других
    # направлений. Каталог — продуктовый актив: из него при онборде берётся выборка
    # под профиль (PM/dev/HR...). См. core/catalog.py.
    """
    CREATE TABLE IF NOT EXISTS channel_catalog (
        username       TEXT PRIMARY KEY,       -- без @, в нижнем регистре
        channel_id     TEXT,                   -- платформенный id (TGStat), если известен
        title          TEXT,
        source         TEXT,                   -- tgstat / discovery / monitored / manual
        posts_seen     INTEGER NOT NULL DEFAULT 0,
        job_posts      INTEGER NOT NULL DEFAULT 0,
        job_rate       REAL NOT NULL DEFAULT 0,
        spam_share     REAL,
        avg_views      REAL,
        posts_per_day  REAL,
        first_post_ts  TEXT,
        last_post_ts   TEXT,
        direction      TEXT,                   -- метка направления (hr/pm/dev/...), NULL пока не размечен
        quality_score  REAL NOT NULL DEFAULT 0,
        tier           TEXT,                   -- shortlist / keep / drop
        status         TEXT NOT NULL DEFAULT 'candidate',
                       -- candidate / shortlisted / subscribed / rejected
        first_seen     TEXT NOT NULL,
        updated_at     TEXT NOT NULL
    )
    """,
    """CREATE TABLE IF NOT EXISTS channel_onboard (
        username TEXT PRIMARY KEY, mode TEXT NOT NULL, status TEXT NOT NULL,
        was_member INTEGER DEFAULT 0, attempts INTEGER DEFAULT 0, last_error TEXT,
        peer_id INTEGER, access_hash INTEGER, last_msg_id INTEGER, quality_score REAL,
        queued_at TEXT, done_at TEXT, left_at TEXT, settings_ok INTEGER DEFAULT 0,
        last_attempt_at TEXT, missing_in_dialogs INTEGER DEFAULT 0, missing_observed_at TEXT,
        join_state TEXT, join_attempts INTEGER DEFAULT 0, starter_set TEXT,
        read_failures INTEGER DEFAULT 0, requested_at TEXT, bot_joined INTEGER DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS tg_autopilot_shadow (
        id INTEGER PRIMARY KEY, vacancy_id INTEGER NOT NULL UNIQUE,
        created_at TEXT NOT NULL, verdict TEXT NOT NULL, reason TEXT,
        score INTEGER, profile_key TEXT, draft TEXT, checks TEXT
    )""",
]

# Колонки, которые разрешено обновлять через update_* (защита от инъекций в SET).
_HH_UPDATABLE = {"title", "company", "url", "cover_letter", "status", "skip_reason",
                 "bot_draft", "letter_variant", "letter_profile",
                 "sent_at", "outcome", "outcome_at", "applied_by", "published_at",
                 "last_attempt_run", "last_recommended_run", "recommendation_data",
                 "recommendation_delivered_at", "match_score", "match_reason", "match_scores"}
_TG_UPDATABLE = {
    "bot_draft", "letter_variant", "letter_profile",
    "text", "matched_keywords", "relevance", "recruiter_contact",
    "apply_method", "apply_url", "status",
    "outreach_text", "outreach_status", "outreach_sent_at", "outreach_by",
    "outcome", "outcome_at", "match_score", "match_reason", "match_scores", "sender_username",
    "user_feedback", "feedback_at", "retry_count", "retry_last_at", "published_at",
    "ping_count", "ping_last_at", "ping_text",
}

# Колонки, добавленные позже базовой схемы — доустанавливаем в существующих БД.
_MIGRATIONS = {
    "tg_autopilot_shadow": {"checks": "TEXT"},
    "habr_vacancies": {"llm_errors": "INTEGER NOT NULL DEFAULT 0",
                       # #145: исходы откликов (/responded habr:<id>) — как у HH/TG.
                       "outcome": "TEXT", "outcome_at": "TEXT"},
    "linkedin_vacancies": {"detail_salary": "TEXT", "search_origin": "TEXT", "desc_sig": "TEXT",
                           # #145: исходы откликов (/responded li:<id>).
                           "outcome": "TEXT", "outcome_at": "TEXT"},
    "channel_onboard": {"settings_ok": "INTEGER DEFAULT 0", "last_attempt_at": "TEXT",
                        "missing_in_dialogs": "INTEGER DEFAULT 0", "missing_observed_at": "TEXT",
                        # #150 К6: стартовый канал читается pull, вступление — фоном:
                        # NULL — не вступать; 'wanted' — вступить; 'final_read' — вступил,
                        # нужен один догон pull до перехода на живое чтение.
                        "join_state": "TEXT", "join_attempts": "INTEGER DEFAULT 0",
                        # #150 К6: id стартового набора (один прогон) и неудачи
                        # подключения на чтение без FloodWait (ожидание набора, 1а).
                        "starter_set": "TEXT", "read_failures": "INTEGER DEFAULT 0",
                        # #164: когда отправлена заявка на вступление.
                        "requested_at": "TEXT",
                        # #164 Ц1: подписку/заявку оформил БОТ (а не владелец): только от
                        # таких каналов /cleanup и /unlisten отписываются.
                        "bot_joined": "INTEGER DEFAULT 0"},
    "tg_vacancies": {"part_no": "INTEGER NOT NULL DEFAULT 0", "is_test": "INTEGER NOT NULL DEFAULT 0", "bot_draft": "TEXT", "letter_variant": "TEXT", "letter_profile": "TEXT", "outreach_by": "TEXT", "apply_method": "TEXT", "apply_url": "TEXT",
                     "content_hash": "TEXT", "outcome": "TEXT", "outcome_at": "TEXT",
                     "sender_id": "INTEGER", "sender_username": "TEXT",
                     "origin_kind": "TEXT", "origin_label": "TEXT",
                     "user_feedback": "TEXT", "feedback_at": "TEXT",
                     "match_score": "INTEGER", "match_reason": "TEXT", "match_scores": "TEXT",
                     "retry_count": "INTEGER DEFAULT 0", "retry_last_at": "TEXT", "published_at": "TEXT",
                     # #116: авто-пинг молчащему рекрутёру
                     "ping_count": "INTEGER NOT NULL DEFAULT 0", "ping_last_at": "TEXT", "ping_text": "TEXT"},
    "hh_applications": {"bot_draft": "TEXT", "letter_variant": "TEXT", "letter_profile": "TEXT", "outcome": "TEXT", "outcome_at": "TEXT",
                        "applied_by": "TEXT",   # 'bot' / 'manual' — дневная квота считает только бота
                        "published_at": "TEXT",  # дата публикации вакансии (ранжирование свежесть×мэтч)
                        "last_attempt_run": "TEXT", "last_recommended_run": "TEXT",
                        "recommendation_data": "TEXT", "recommendation_delivered_at": "TEXT",
                        "match_score": "INTEGER", "match_reason": "TEXT", "match_scores": "TEXT"},
    "discovered_channels": {"value_score": "REAL", "tier": "TEXT",
                            "channel_id": "INTEGER", "access_hash": "INTEGER",
                            "peer_rejected_at": "TEXT"},
    # Метаданные канала из TGStat extended=1. Через миграцию, а не в SCHEMA: таблица
    # channel_catalog уже могла быть создана предыдущей версией без этих колонок.
    "channel_catalog": {"subscribers": "INTEGER", "peer_type": "TEXT",
                        "category": "TEXT", "language": "TEXT", "country": "TEXT",
                        "spam_share": "REAL", "domain": "TEXT",
                        # deprecated 14.11 (#153): никем не читается, раскладка онборда идёт
                        # по purpose_direction. Колонку не удаляем: старые БД её уже имеют.
                        "direction_hits": "TEXT",
                        "reject_reason": "TEXT", "kind": "TEXT", "purpose": "TEXT",
                        "purpose_direction": "TEXT", "liveness": "TEXT", "labeled_at": "TEXT",
                        # JSON-массив строк: свежие тексты постов из пула (#153, ранжирование
                        # стартового набора по словам профиля у всех операторов одинаково).
                        "sample_posts": "TEXT"},
}
_LI_UPDATABLE = {"text", "status", "skip_reason", "sent_at"}
# Время последнего несброшенного transient-сбоя резолва кандидата (NULL = сбоев нет): такие
# кандидаты идут в конец очереди скрининга (#178), чтобы не блокировать остальных.
_LAST_RESOLVE_FAIL = (
    "(SELECT MAX(f.ts) FROM action_log f WHERE f.module='discovery' AND f.action='resolve_fail' "
    "AND f.target=discovered_channels.username AND f.id > COALESCE("
    "(SELECT MAX(o.id) FROM action_log o WHERE o.module='discovery' AND o.action='resolve_ok' "
    "AND o.target=discovered_channels.username), 0))")
_DC_UPDATABLE = {"title", "subscribers", "source", "status", "screened_posts",
                 "relevant_posts", "relevance_rate", "seen_in", "screened_at",
                 "value_score", "tier", "channel_id", "access_hash", "peer_rejected_at"}
# Каталог: 'first_seen' и 'updated_at' не здесь — их ведёт сам upsert.
_CATALOG_UPDATABLE = {"channel_id", "title", "source", "posts_seen", "job_posts",
                      "job_rate", "avg_views", "posts_per_day", "first_post_ts",
                      "last_post_ts", "direction", "quality_score", "tier", "status",
                      "subscribers", "peer_type", "category", "language", "country", "spam_share",
                      "domain", "reject_reason"}


def _catalog_columns_without_samples() -> tuple[str, ...]:
    """Все колонки channel_catalog (SCHEMA + `_MIGRATIONS`) кроме `sample_posts`.

    `sample_posts` до ~10 КБ на строку и нужен только ранжированию предпросмотра онборда,
    поэтому обычные выборки каталога его не тянут. Список строится из самой схемы, чтобы
    новая колонка не потерялась молча (тест сверяет с реальной таблицей).
    """
    statement = next(item for item in SCHEMA if "TABLE IF NOT EXISTS channel_catalog " in item)
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(statement)
        base = [row[1] for row in conn.execute("PRAGMA table_info(channel_catalog)")]
    finally:
        conn.close()
    columns = [*base, *(column for column in _MIGRATIONS["channel_catalog"] if column not in base)]
    return tuple(column for column in columns if column != "sample_posts")


CATALOG_COLUMNS_NO_SAMPLES = _catalog_columns_without_samples()
_CATALOG_SELECT_LIGHT = ", ".join(CATALOG_COLUMNS_NO_SAMPLES)


def utcnow_iso() -> str:
    return datetime.now(UTC).isoformat()


def connect_readonly(path: str | Path) -> sqlite3.Connection:
    """Открыть существующую БД только для чтения."""
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def backup_database(path: str | Path, tag: str) -> Path:
    """Create an exclusive SQLite backup, removing a partial copy on failure."""
    folder = Path(path).parent / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    base = folder / f"db.sqlite.{datetime.now():%Y%m%d-%H%M%S}.{tag}"
    target = base
    created = False
    try:
        suffix = 0
        while True:
            try:
                with target.open("xb"):
                    created = True
                break
            except FileExistsError:
                suffix += 1
                target = base.with_name(f"{base.name}.{suffix}")
        with closing(connect_readonly(path)) as source, closing(sqlite3.connect(target)) as dest:
            source.backup(dest)
    except Exception:
        if created:
            target.unlink(missing_ok=True)
        raise
    return target


def cache_key(*parts: str) -> str:
    """Стабильный ключ кэша из произвольных строк."""
    joined = "\x1f".join(parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


_URL_RE = re.compile(r"https?://\S+")
_NONWORD_RE = re.compile(r"[^0-9a-zа-яё]+")
CONTAINMENT_MIN_LEN = 200
CONTAINMENT_MAX_EXTRA = 0.20
CONTAINMENT_WINDOW_HOURS = 48
CONTAINMENT_MAX_CANDIDATES = 500


def _normalize_content(text: str) -> str:
    text = (text or "").lower().replace("ё", "е")
    return _NONWORD_RE.sub("", _URL_RE.sub("", text))


def content_hash(text: str) -> str:
    """Хэш нормализованного текста поста — для дедупа кросс-канальных репостов.
    Нормализация: lower, убрать ссылки (часто с трекингом канала), оставить только
    буквы/цифры (эмодзи, пунктуация, пробелы игнорируются). Пустой текст -> ''."""
    t = _normalize_content(text)
    if not t:
        return ""
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


def _containment_parts(text: str) -> tuple[str, str]:
    plain = _normalize_content(text)
    text = _URL_RE.sub("", (text or "").lower().replace("ё", "е"))
    aware = re.sub(
        r"[^0-9a-zа-яё]+",
        lambda m: "|" if (m.start() > 0 and m.end() < len(text)
                          and text[m.start() - 1] in "0123456789"
                          and text[m.end()] in "0123456789") else "",
        text,
    )
    return plain, aware


def _contained_same_vacancy(first: tuple[str, str], second: tuple[str, str]) -> bool:
    shorter, longer = sorted((first, second), key=lambda parts: len(parts[0]))
    shorter_aware = shorter[1]
    pattern = ((r"(?<!\d)" if shorter_aware[:1].isdigit() else "")
               + re.escape(shorter_aware)
               + (r"(?!\d)" if shorter_aware[-1:].isdigit() else ""))
    return (len(shorter[0]) >= CONTAINMENT_MIN_LEN and shorter[0] in longer[0]
            and (len(longer[0]) - len(shorter[0])) / len(longer[0]) <= CONTAINMENT_MAX_EXTRA
            and bool(re.search(pattern, longer[1])))


def _contained_apply_urls_compatible(
    first_text: str, first_url: str | None, first_parts: tuple[str, str],
    second_text: str, second_url: str | None, second_parts: tuple[str, str],
) -> bool:
    if first_url == second_url:
        return True
    shorter, longer = sorted(
        ((first_text, first_url, first_parts), (second_text, second_url, second_parts)),
        key=lambda post: len(post[2][0]),
    )

    def occurs(target: str, text: str) -> bool:
        target = target.rstrip("/")
        return bool(target and re.search(
            r"(?<![\w@./-])" + re.escape(target) + r"(?![\w/?#&=%-])", text or "", re.I,
        ))

    return ((longer[1] is None or not occurs(longer[1], shorter[0]))
            and (shorter[1] is None or occurs(shorter[1], longer[0])))


def contained_same_vacancy(first: str, second: str) -> bool:
    """Match long posts containing the same vacancy with a small addition."""
    return _contained_same_vacancy(_containment_parts(first), _containment_parts(second))


def nearly_same_vacancy(first: str, second: str) -> bool:
    """Conservative comparison of long posts from the same source and contact."""
    # A tiny change to salary, working hours, experience or a link can describe a
    # different offer even when almost all surrounding text is identical.
    if re.findall(r"\d+(?:[.,]\d+)?", first or "") != re.findall(r"\d+(?:[.,]\d+)?", second or ""):
        return False
    if _URL_RE.findall(first or "") != _URL_RE.findall(second or ""):
        return False
    def normalize(text: str) -> str:
        text = _URL_RE.sub("", (text or "").lower().replace("ё", "е"))
        return re.sub(r"\s+", " ", text).strip()

    a, b = normalize(first), normalize(second)
    if min(len(a), len(b)) < 400 or min(len(a), len(b)) / max(len(a), len(b)) < 0.98:
        return False
    return SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.98


def _db_locked(method):
    """Serialize access to the shared SQLite connection across worker threads."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


# #164 Р1: pull-строка с отметкой заявки = истёкшая заявка (единственное место правила).
EXPIRED_REQUEST_SQL = "(mode='pull' AND requested_at IS NOT NULL)"


class DB:
    def __init__(self, path: str | Path):
        self._lock = RLock()
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.init()

    @_db_locked
    def init(self) -> None:
        for stmt in SCHEMA:
            self.conn.execute(stmt)
        self._migrate()
        self.conn.commit()

    @_db_locked
    def _migrate(self) -> None:
        """Идемпотентно доустанавливает недостающие колонки (SQLite не умеет
        ADD COLUMN IF NOT EXISTS)."""
        requested_at_added = False
        bot_joined_added = False
        for table, cols in _MIGRATIONS.items():
            existing = {r["name"] for r in
                        self.conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for col, coltype in cols.items():
                if col not in existing:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {coltype}")
                    if table == "channel_onboard" and col == "requested_at":
                        requested_at_added = True
                    if table == "channel_onboard" and col == "bot_joined":
                        bot_joined_added = True
                    if table == "hh_applications" and col == "recommendation_delivered_at":
                        # Legacy matched rows cannot distinguish delivered vs queued.
                        # Conservatively avoid re-sending old cards after upgrade.
                        self.conn.execute("UPDATE hh_applications SET recommendation_delivered_at=created_at "
                                          "WHERE status='matched'")
        self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_tg_vac_part "
                          "ON tg_vacancies(source_channel, message_id, part_no)")
        self.conn.execute("DROP INDEX IF EXISTS ux_tg_vac")
        if requested_at_added:
            self.conn.execute("UPDATE channel_onboard SET requested_at=? WHERE status='requested'",
                              (utcnow_iso(),))
        if bot_joined_added:
            # Консервативно: 1 только там, где подписку/заявку точно оформил бот —
            # push-вступления онбординга (без was_member) и отправленные заявки.
            self.conn.execute(
                "UPDATE channel_onboard SET bot_joined=1 WHERE COALESCE(was_member, 0)=0 AND "
                "((mode='push' AND status IN ('active', 'requested')) OR status='requested' "
                "OR requested_at IS NOT NULL)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS ix_linkedin_status ON linkedin_vacancies(status)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS ix_board_status ON board_vacancies(status)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS ix_board_norm_key ON board_vacancies(norm_key)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS ix_habr_status ON habr_vacancies(status)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS ix_tg_threads_peer ON tg_threads(peer_id)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS ix_tg_is_test ON tg_vacancies(is_test)")
        # #178: счётчик сбоев резолва discovery и очередь скрининга ходят в action_log по target
        self.conn.execute("CREATE INDEX IF NOT EXISTS ix_action_log_module_action_target "
                          "ON action_log(module, action, target)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS ix_onboard_starter_set "
                          "ON channel_onboard(starter_set)")
        if not self.conn.execute("SELECT 1 FROM kv WHERE key=?", ("migr_tg_outreach_by_v1",)).fetchone():
            self.conn.execute("UPDATE tg_vacancies SET outreach_by=CASE WHEN COALESCE(outreach_text,'')<>'' THEN 'bot' ELSE 'manual' END WHERE outreach_status='sent' AND outreach_by IS NULL")
            self.conn.execute("INSERT INTO kv(key,value,updated_at) VALUES (?,?,?)", ("migr_tg_outreach_by_v1", "1", utcnow_iso()))
        self.conn.execute("CREATE TABLE IF NOT EXISTS hh_delivered (vacancy_id TEXT PRIMARY KEY, delivered_at TEXT NOT NULL)")
        self.conn.execute("INSERT OR IGNORE INTO hh_delivered SELECT vacancy_id, recommendation_delivered_at FROM hh_applications WHERE recommendation_delivered_at IS NOT NULL")
        if not self.conn.execute("SELECT 1 FROM kv WHERE key=?", ("migr_hh_reply_to_viewed_v1",)).fetchone():
            self.conn.execute("UPDATE hh_applications SET outcome='viewed' WHERE outcome='reply'")
            self.conn.execute("INSERT INTO kv(key, value, updated_at) VALUES (?,?,?)",
                              ("migr_hh_reply_to_viewed_v1", "1", utcnow_iso()))
        if not self.conn.execute("SELECT 1 FROM kv WHERE key=?", ("migr_hh_interview_to_pending_v1",)).fetchone():
            self.conn.execute("UPDATE hh_applications SET outcome='invite_pending' WHERE outcome='interview'")
            self.conn.execute("INSERT INTO kv(key, value, updated_at) VALUES (?,?,?)",
                              ("migr_hh_interview_to_pending_v1", "1", utcnow_iso()))
        # Классифицировать уже накопленные HH-отклики на бот/ручной (одноразово, после
        # ALTER applied_by). Эвристика: бот всегда генерит сопроводительное, ручной/няня — нет.
        self.conn.execute(
            "UPDATE hh_applications SET applied_by = "
            "CASE WHEN cover_letter IS NOT NULL AND cover_letter <> '' THEN 'bot' ELSE 'manual' END "
            "WHERE applied_by IS NULL")
        # Проставить content_hash строкам без него (одноразово: после первого прохода
        # NULL не останется). Нужно для дедупа репостов против уже накопленной истории.
        need = self.conn.execute(
            "SELECT id, text FROM tg_vacancies WHERE content_hash IS NULL"
        ).fetchall()
        for r in need:
            self.conn.execute(
                "UPDATE tg_vacancies SET content_hash=? WHERE id=?",
                (content_hash(r["text"] or ""), r["id"]),
            )
        # индекс по content_hash создаём ЗДЕСЬ (после ALTER), а не в SCHEMA —
        # иначе на старой БД колонки ещё нет на момент выполнения SCHEMA
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_tg_content ON tg_vacancies(content_hash)")
        # Discovery: убрать из очереди ревью каналы без HR-постов (relevant_posts=0 -> ценности
        # нет; домен-фит/размер больше не тащат крипто-мусор в 'review'). Одноразово и идемпотентно:
        # новый value_score такие каналы уже скипает, повторный старт ничего не меняет.
        # Порог захардкожен как <1 НАМЕРЕННО: чистим только текущий мусор с нулём HR-постов,
        # не привязываясь к cfg.value_relevant_min (миграция не читает конфиг).
        self.conn.execute(
            "UPDATE discovered_channels SET tier='skip', value_score=0 "
            "WHERE tier='review' AND COALESCE(relevant_posts, 0) < 1")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_onboard_status_mode ON channel_onboard(status, mode)")
        # Каталог каналов: индексы здесь (а не в SCHEMA) по той же причине, что выше —
        # на старой БД таблицы/колонок могло ещё не быть на момент выполнения SCHEMA.
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_catalog_tier ON channel_catalog(tier)")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_catalog_direction ON channel_catalog(direction)")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_catalog_score ON channel_catalog(quality_score)")

    @_db_locked
    def close(self) -> None:
        self.conn.close()

    # ---------------- журнал ----------------
    @_db_locked
    def log(self, module: str, action: str, target: str | None = None,
            result: str | None = None, detail: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO action_log(ts, module, action, target, result, detail) "
            "VALUES (?,?,?,?,?,?)",
            (utcnow_iso(), module, action, target, result, detail),
        )
        self.conn.commit()

    # ---------------- durable key-value (мелкое состояние между рестартами) ----------------
    @_db_locked
    def failure_event_counts(self, since: str, until: str) -> dict[str, int]:
        rows = self.conn.execute(
            """SELECT action, COUNT(*) AS n FROM action_log
               WHERE result='event' AND ts >= ? AND ts < ?
                 AND ((module='tg' AND action='flood_wait') OR
                      (module='hh' AND action IN
                       ('captcha', 'relogin', 'analysis_unparsed', 'auto_deferred')))
               GROUP BY action""", (since, until)).fetchall()
        return {row['action']: row['n'] for row in rows}

    @_db_locked
    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    @_db_locked
    def set_meta(self, key: str, value: str) -> None:
        self._write_meta(key, value)
        self.conn.commit()

    def _write_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO kv(key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
            "updated_at=excluded.updated_at",
            (key, value, utcnow_iso()),
        )

    @_db_locked
    def delete_meta(self, key: str) -> None:
        self.conn.execute("DELETE FROM kv WHERE key=?", (key,))
        self.conn.commit()

    @_db_locked
    def next_onboard_observation(self) -> int:
        """Persist a strictly increasing order for fetch starts and strike records."""
        key = 'onboard_observation_sequence'
        current = self.get_meta(key)
        value = int(current or 0) + 1
        self.set_meta(key, str(value))
        return value

    # ---------------- кэш LLM ----------------
    @_db_locked
    def cache_get(self, key: str) -> str | None:
        row = self.conn.execute(
            "SELECT response FROM llm_cache WHERE key=?", (key,)
        ).fetchone()
        return row["response"] if row else None

    @_db_locked
    def cache_set(self, key: str, kind: str, response: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO llm_cache(key, kind, response, created_at) "
            "VALUES (?,?,?,?)",
            (key, kind, response, utcnow_iso()),
        )
        self.conn.commit()

    # ---------------- Часть 1/3: tg_vacancies ----------------
    @_db_locked
    def tg_seen(self, source_channel: str, message_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM tg_vacancies WHERE source_channel=? AND message_id=?",
            (source_channel, message_id),
        ).fetchone()
        return row is not None

    @_db_locked
    def add_tg_vacancy(self, source_channel: str, message_id: int, text: str,
                       matched_keywords: str = "", relevance: str = "maybe",
                       recruiter_contact: str | None = None,
                       apply_method: str | None = None,
                       apply_url: str | None = None,
                       status: str = "new", sender_id: int | None = None,
                       sender_username: str | None = None,
                       origin_kind: str | None = None, origin_label: str | None = None,
                       published_at: str | None = None, retry_last_at: str | None = None,
                       is_test: bool = False, part_no: int = 0, _commit: bool = True) -> int:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO tg_vacancies"
            "(source_channel, message_id, text, content_hash, matched_keywords, relevance, "
            " recruiter_contact, apply_method, apply_url, status, created_at, "
            " sender_id, sender_username, origin_kind, origin_label, published_at, retry_last_at, is_test, part_no) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (source_channel, message_id, text, content_hash(text), matched_keywords,
             relevance, recruiter_contact, apply_method, apply_url, status, utcnow_iso(),
             sender_id, sender_username, origin_kind, origin_label, published_at, retry_last_at, int(is_test), part_no),
        )
        if _commit:
            self.conn.commit()
        if cur.rowcount:
            return cur.lastrowid
        row = self.conn.execute(
            "SELECT id FROM tg_vacancies WHERE source_channel=? AND message_id=? AND part_no=?",
            (source_channel, message_id, part_no),
        ).fetchone()
        return row["id"]

    @_db_locked
    def add_tg_vacancy_parts(self, rows: list[dict]) -> list[int]:
        """Insert all rows of a post in one transaction."""
        with self.conn:
            return [self.add_tg_vacancy(**row, _commit=False) for row in rows]

    @_db_locked
    def delete_test_tg_vacancies(self) -> int:
        with self.conn:
            self.conn.execute("DELETE FROM tg_threads WHERE vacancy_id IN "
                              "(SELECT id FROM tg_vacancies WHERE is_test=1)")
            return self.conn.execute("DELETE FROM tg_vacancies WHERE is_test=1").rowcount

    @_db_locked
    def tg_content_digested(self, content_hash_val: str, apply_url: str | None = None, exclude_post=None) -> bool:
        """Был ли уже переслан в дайджест пост с таким же содержимым (из любого
        канала)? Для дедупа кросс-канальных репостов. Пустой хэш -> False."""
        if not content_hash_val:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM tg_vacancies WHERE is_test=0 AND content_hash=? AND status='digested' "
            "AND apply_url IS ? AND (? IS NULL OR source_channel<>? OR message_id<>?) LIMIT 1",
            (content_hash_val, apply_url, exclude_post[0] if exclude_post else None,
             exclude_post[0] if exclude_post else None, exclude_post[1] if exclude_post else None),
        ).fetchone()
        return row is not None

    @_db_locked
    def tg_contained_digested(self, text: str, apply_url: str | None = None, exclude_post=None) -> bool:
        """Find a recently delivered cross-channel post containing the same vacancy."""
        incoming = _containment_parts(text)
        if len(incoming[0]) < CONTAINMENT_MIN_LEN:
            return False
        cutoff = (datetime.now(UTC) - timedelta(hours=CONTAINMENT_WINDOW_HOURS)).isoformat()
        # Raw posts can include URLs, emoji and punctuation removed by normalization;
        # allow substantially more variation than the normalized 20% rule.
        raw_len = len(text or "")
        rows = self.conn.execute(
            "SELECT text, apply_url FROM tg_vacancies WHERE is_test=0 AND status='digested' "
            "AND created_at >= ? AND length(text) BETWEEN ? AND ? "
            "AND (? IS NULL OR source_channel<>? OR message_id<>?) ORDER BY id DESC LIMIT ?",
            (cutoff, int(raw_len * 0.5), int(raw_len * 2) + 200,
             exclude_post[0] if exclude_post else None, exclude_post[0] if exclude_post else None,
             exclude_post[1] if exclude_post else None, CONTAINMENT_MAX_CANDIDATES),
        ).fetchall()
        for row in rows:
            candidate = _containment_parts(row["text"])
            if (_contained_same_vacancy(incoming, candidate)
                    and _contained_apply_urls_compatible(
                        text, apply_url, incoming, row["text"], row["apply_url"], candidate)):
                return True
        return False

    @_db_locked
    def tg_similar_digested(self, source: str, contact: str | None, text: str,
                            apply_url: str | None = None, exclude_post=None) -> bool:
        """Only compare already delivered long posts with the same source and contact."""
        if not contact or len(text or "") < 400:
            return False
        rows = self.conn.execute(
            "SELECT text, apply_url FROM tg_vacancies WHERE is_test=0 AND source_channel=? COLLATE NOCASE "
            "AND recruiter_contact=? COLLATE NOCASE AND status='digested' "
            "AND created_at >= datetime('now', '-90 days') "
            "AND (? IS NULL OR source_channel<>? OR message_id<>?) ORDER BY id DESC LIMIT 100",
            (source, contact, exclude_post[0] if exclude_post else None,
             exclude_post[0] if exclude_post else None, exclude_post[1] if exclude_post else None),
        ).fetchall()
        return any(row["apply_url"] == apply_url and nearly_same_vacancy(text, row["text"])
                   for row in rows)

    @_db_locked
    def get_tg_vacancy(self, vac_id: int):
        return self.conn.execute("SELECT * FROM tg_vacancies WHERE id=?", (vac_id,)).fetchone()

    @_db_locked
    def tg_retry_candidates(self):
        return self.conn.execute(
            "SELECT * FROM tg_vacancies WHERE is_test=0 AND status='new' "
            "AND relevance IN ('error','relevant','maybe') ORDER BY id"
        ).fetchall()

    @_db_locked
    def tg_deferred(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM tg_vacancies WHERE is_test=0 AND outreach_status='deferred' ORDER BY created_at DESC"
        ).fetchall()

    @_db_locked
    def update_tg_vacancy(self, vac_id: int, **fields: Any) -> None:
        self._update("tg_vacancies", _TG_UPDATABLE, vac_id, fields)

    @_db_locked
    def tg_reply_candidates(self):
        return self.conn.execute("SELECT id,recruiter_contact,sender_username,created_at,outreach_status,outreach_sent_at,outreach_by,outcome FROM tg_vacancies WHERE is_test=0 AND status='digested' AND apply_method='telegram' AND COALESCE(origin_kind,'')<>'forward'").fetchall()

    @_db_locked
    def tg_autoping_rows(self):
        """#116: отправленные ботом ЛС-аутричи (кандидаты в авто-пинг; отбор — чистое правило part_tg_outreach.autoping)."""
        return self.conn.execute(
            "SELECT id,recruiter_contact,sender_username,text,outreach_text,outreach_sent_at,letter_profile,ping_count,ping_last_at,ping_text,outcome,user_feedback "
            "FROM tg_vacancies WHERE is_test=0 AND status='digested' AND apply_method='telegram' AND COALESCE(origin_kind,'')<>'forward' "
            "AND outreach_status='sent' AND outreach_by='bot' AND outreach_sent_at IS NOT NULL").fetchall()

    @_db_locked
    def tg_ping_counts(self, since_iso: str, until_iso: str) -> tuple[int, int]:
        """#116: (авто-пингов за окно по `ping_last_at`, всего). Пинг один на вакансию-аутрич: считаем ping_count."""
        row = self.conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN ping_last_at>=? AND ping_last_at<? THEN ping_count ELSE 0 END),0) AS win, "
            "COALESCE(SUM(ping_count),0) AS total FROM tg_vacancies WHERE is_test=0 AND ping_count>0", (since_iso, until_iso)).fetchone()
        return int(row["win"]), int(row["total"])

    @_db_locked
    def tg_replied_usernames(self) -> set[str]:
        """#116: юзернеймы (нижний регистр, без @), от которых по данным сканера ответов был хоть один входящий."""
        rows = self.conn.execute("SELECT username FROM tg_threads WHERE last_in_msg_id IS NOT NULL AND username IS NOT NULL").fetchall()
        return {row["username"].lstrip("@").lower() for row in rows}

    @_db_locked
    def tg_mark_ping(self, vac_id: int, text: str, at_iso: str) -> None:
        """#116: ping_count+1 (атомарно в SQL; зовётся ДО отправки — не больше одного пинга при сбое после отправки)."""
        self.conn.execute("UPDATE tg_vacancies SET ping_count=COALESCE(ping_count,0)+1, ping_last_at=?, ping_text=? WHERE id=?",
                          (at_iso, text, vac_id))
        self.conn.commit()

    @_db_locked
    def tg_thread_upsert(self, peer_id, username, vacancy_id, *, first_out_msg_id=None,
                         first_out_at=None, last_in_msg_id=None, last_in_at=None, last_class=None):
        self.conn.execute("""INSERT INTO tg_threads(peer_id,username,vacancy_id,first_out_msg_id,first_out_at,last_in_msg_id,last_in_at,last_class,classified_at,created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(peer_id,vacancy_id) DO UPDATE SET
            username=COALESCE(excluded.username,tg_threads.username),
            first_out_at=CASE WHEN excluded.first_out_msg_id IS NOT NULL AND (tg_threads.first_out_msg_id IS NULL OR excluded.first_out_msg_id<tg_threads.first_out_msg_id) THEN excluded.first_out_at ELSE tg_threads.first_out_at END,
            first_out_msg_id=CASE WHEN excluded.first_out_msg_id IS NOT NULL AND (tg_threads.first_out_msg_id IS NULL OR excluded.first_out_msg_id<tg_threads.first_out_msg_id) THEN excluded.first_out_msg_id ELSE tg_threads.first_out_msg_id END,
            last_in_at=CASE WHEN excluded.last_in_msg_id IS NOT NULL AND (tg_threads.last_in_msg_id IS NULL OR excluded.last_in_msg_id>=tg_threads.last_in_msg_id) THEN excluded.last_in_at ELSE tg_threads.last_in_at END,
            last_in_msg_id=CASE WHEN excluded.last_in_msg_id IS NULL THEN tg_threads.last_in_msg_id WHEN tg_threads.last_in_msg_id IS NULL THEN excluded.last_in_msg_id ELSE MAX(tg_threads.last_in_msg_id,excluded.last_in_msg_id) END,
            last_class=COALESCE(excluded.last_class,tg_threads.last_class), classified_at=COALESCE(excluded.classified_at,tg_threads.classified_at)""",
            (peer_id,username,vacancy_id,first_out_msg_id,first_out_at,last_in_msg_id,last_in_at,last_class,utcnow_iso() if last_class else None,utcnow_iso()))
        self.conn.commit()

    @_db_locked
    def tg_thread_last_in_ids(self, peer_id) -> dict[int, int]:
        rows = self.conn.execute(
            'SELECT vacancy_id, last_in_msg_id FROM tg_threads WHERE peer_id=?',
            (peer_id,)).fetchall()
        return {row['vacancy_id']: row['last_in_msg_id'] or 0 for row in rows}

    @_db_locked
    def tg_mark_applied_manual(self, vac_id, at_iso):
        cur = self.conn.execute("UPDATE tg_vacancies SET outreach_status='sent',outreach_sent_at=?,outreach_by='manual' WHERE id=? AND (outreach_status IS NULL OR outreach_status<>'sent')", (at_iso,vac_id))
        self.conn.commit()
        return cur.rowcount == 1

    @_db_locked
    def tg_set_outcome_if(self, vac_id, outcome, expected_prev):
        cur = self.conn.execute("UPDATE tg_vacancies SET outcome=?,outcome_at=? WHERE id=? AND outcome IS ?", (outcome,utcnow_iso(),vac_id,expected_prev))
        self.conn.commit()
        return cur.rowcount == 1

    @_db_locked
    def tg_replies_save_cursor(self, peer_id, cursor, vacancy_id):
        now = utcnow_iso()
        with self.conn:
            for key, value in ((f'tg_replies_cursor:{peer_id}', str(cursor)),
                               (f'tg_replies_current:{peer_id}', str(vacancy_id) if vacancy_id is not None else '')):
                self.conn.execute("INSERT INTO kv(key,value,updated_at) VALUES (?,?,?) "
                                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                                  (key, value, now))

    @_db_locked
    def tg_pending_outreach(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM tg_vacancies "
            "WHERE is_test=0 AND relevance='relevant' AND recruiter_contact IS NOT NULL "
            "AND (outreach_status IS NULL OR outreach_status='pending') "
            "ORDER BY created_at"
        ).fetchall()

    @_db_locked
    def tg_without_contact(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM tg_vacancies "
            "WHERE is_test=0 AND relevance='relevant' AND recruiter_contact IS NULL "
            "ORDER BY created_at DESC"
        ).fetchall()

    @_db_locked
    def tg_outreach_autopilot_candidates(self, min_score: int, limit: int = 1) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM tg_vacancies WHERE is_test=0 AND apply_method='telegram' "
            "AND (origin_kind IS NULL OR origin_kind!='forward') "
            "AND match_score IS NOT NULL AND match_score>=? "
            "AND (outreach_status IS NULL OR outreach_status='pending') "
            "ORDER BY match_score DESC, created_at ASC LIMIT ?", (min_score, limit)
        ).fetchall()

    @_db_locked
    def tg_autopilot_shadow_candidates(self, min_score, since_iso, limit=1):
        return self.conn.execute(
            "SELECT * FROM tg_vacancies WHERE is_test=0 AND apply_method='telegram' "
            "AND (origin_kind IS NULL OR origin_kind!='forward') "
            "AND match_score IS NOT NULL AND match_score>=? AND created_at>=? "
            "AND id NOT IN (SELECT vacancy_id FROM tg_autopilot_shadow) "
            "ORDER BY created_at ASC, id ASC LIMIT ?", (min_score, since_iso, limit)
        ).fetchall()

    @_db_locked
    def add_tg_autopilot_shadow(self, vacancy_id, verdict, reason, score, profile_key, draft, checks=None):
        self.conn.execute(
            "INSERT OR IGNORE INTO tg_autopilot_shadow "
            "(vacancy_id, created_at, verdict, reason, score, profile_key, draft, checks) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (vacancy_id, utcnow_iso(), verdict, reason, score, profile_key, draft, json.dumps(checks, ensure_ascii=False) if checks is not None else None),
        )
        self.conn.commit()

    @_db_locked
    def tg_autopilot_shadow_rows(self, since_iso):
        return self.conn.execute(
            "SELECT s.verdict, s.reason, s.score, s.vacancy_id, s.created_at, s.checks, "
            "v.outreach_status, v.created_at AS vacancy_created_at "
            "FROM tg_autopilot_shadow s JOIN tg_vacancies v ON v.id=s.vacancy_id "
            "WHERE v.is_test=0 AND s.created_at>=? ORDER BY s.created_at DESC, s.id DESC",
            (since_iso,),
        ).fetchall()

    @_db_locked
    def tg_autopilot_shadow_send_count(self, since_iso, until_iso):
        return self.conn.execute(
            "SELECT COUNT(*) FROM tg_autopilot_shadow "
            "WHERE verdict='send' AND created_at>=? AND created_at<?", (since_iso, until_iso)
        ).fetchone()[0]

    @_db_locked
    def tg_no_contact_list(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM tg_vacancies WHERE is_test=0 AND relevance='relevant' "
            "AND (outreach_status='no_contact' OR recruiter_contact IS NULL) "
            "AND (outreach_status IS NULL OR outreach_status NOT IN ('sent', 'skipped', 'deferred')) "
            "ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)
        ).fetchall()

    @_db_locked
    def tg_status_counts(self) -> tuple[int, int]:
        row = self.conn.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN status='digested' THEN 1 ELSE 0 END) AS digested "
            "FROM tg_vacancies WHERE is_test=0"
        ).fetchone()
        return row["total"], row["digested"] or 0

    # ---------------- Часть 2: hh_applications ----------------
    @_db_locked
    def hh_has_sent(self) -> bool:
        return self.conn.execute("SELECT 1 FROM hh_applications WHERE status='sent' LIMIT 1").fetchone() is not None

    @_db_locked
    def hh_canary_candidates(self, limit: int = 2) -> list[str]:
        return [row[0] for row in self.conn.execute(
            "SELECT vacancy_id FROM hh_applications WHERE status IN ('matched','skipped','declined','deferred') "
            "AND (skip_reason IS NULL OR skip_reason != 'уже откликались') "
            "AND vacancy_id GLOB '[0-9]*' ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()]

    @_db_locked
    def hh_get(self, vacancy_id: str):
        return self.conn.execute(
            "SELECT * FROM hh_applications WHERE vacancy_id=?", (vacancy_id,)
        ).fetchone()

    @_db_locked
    def hh_deferred(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM hh_applications WHERE status='deferred' ORDER BY created_at DESC"
        ).fetchall()

    @_db_locked
    def hh_delivered(self, vacancy_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM hh_delivered WHERE vacancy_id=?", (vacancy_id,)).fetchone() is not None

    @_db_locked
    def mark_hh_delivered(self, vacancy_id: str) -> None:
        self.conn.execute("INSERT OR IGNORE INTO hh_delivered VALUES (?, ?)", (vacancy_id, utcnow_iso()))
        self.conn.commit()

    @_db_locked
    def hh_canonical_seen(self, key: str, within_days: int) -> bool:
        cutoff = (datetime.now(UTC) - timedelta(days=within_days)).isoformat()
        return self.conn.execute(
            "SELECT 1 FROM hh_canonical_delivered WHERE key=? AND delivered_at >= ?",
            (key, cutoff),
        ).fetchone() is not None

    @_db_locked
    def mark_hh_canonical_delivered(self, key: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO hh_canonical_delivered VALUES (?, ?)",
                          (key, utcnow_iso()))
        self.conn.commit()

    @_db_locked
    def unmark_hh_canonical_delivered(self, key: str) -> None:
        """Let a card come back in the next cycle (the owner postponed it at the style warning)."""
        self.conn.execute("DELETE FROM hh_canonical_delivered WHERE key=?", (key,))
        self.conn.commit()

    @_db_locked
    def hh_seen(self, vacancy_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM hh_applications WHERE vacancy_id=?", (vacancy_id,)
        ).fetchone()
        return row is not None

    @_db_locked
    def hh_recovery_candidates(self, run_id: str) -> list[sqlite3.Row]:
        """Get pre-send HH work that was interrupted or left awaiting a user decision.

        A found row is retried once per process run. Matched/drafted rows are surfaced
        once per run. Sent and ambiguous in-flight sends are deliberately excluded.
        """
        return self.conn.execute(
            "SELECT * FROM hh_applications WHERE "
            "(status IN ('found','failed') AND COALESCE(last_attempt_run, '')<>?) OR "
            "(status='matched' AND recommendation_delivered_at IS NULL "
            "AND COALESCE(last_recommended_run, '')<>?) OR "
            "(status='drafted' AND COALESCE(last_recommended_run, '')<>?) "
            "ORDER BY created_at ASC", (run_id, run_id, run_id)
        ).fetchall()

    @_db_locked
    def hh_release_unsent_batch(self, run_id: str) -> int:
        """Retry cards prepared in a batch that failed before delivery began."""
        cur = self.conn.execute(
            "UPDATE hh_applications SET last_recommended_run=NULL "
            "WHERE status='matched' AND recommendation_delivered_at IS NULL "
            "AND last_recommended_run=?", (run_id,))
        self.conn.commit()
        return cur.rowcount

    @_db_locked
    def hh_release_recommendations(self, ids: list[str]) -> None:
        """Release only undelivered matched recommendations belonging to this batch."""
        self.conn.executemany(
            "UPDATE hh_applications SET last_recommended_run=NULL "
            "WHERE vacancy_id=? AND status='matched' AND recommendation_delivered_at IS NULL",
            ((vac_id,) for vac_id in ids),
        )
        self.conn.commit()

    @_db_locked
    def recover_interrupted_outbound(self) -> dict[str, int]:
        """Move ambiguous sends to manual reconciliation; never blindly resend them."""
        hh = self.conn.execute(
            "UPDATE hh_applications SET status='needs_manual', skip_reason=? "
            "WHERE status='submitting'",
            ("Процесс остановился во время отклика; проверь HH перед повтором",),
        ).rowcount
        tg = self.conn.execute(
            "UPDATE tg_vacancies SET outreach_status='needs_manual' "
            "WHERE is_test=0 AND outreach_status='sending'"
        ).rowcount
        if hh or tg:
            self.conn.commit()
        return {"hh": hh, "tg": tg}

    @_db_locked
    def add_hh(self, vacancy_id: str, title: str = "", company: str = "",
               url: str = "", status: str = "found") -> int:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO hh_applications"
            "(vacancy_id, title, company, url, status, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (vacancy_id, title, company, url, status, utcnow_iso()),
        )
        self.conn.commit()
        if cur.lastrowid:
            return cur.lastrowid
        row = self.conn.execute(
            "SELECT id FROM hh_applications WHERE vacancy_id=?", (vacancy_id,)
        ).fetchone()
        return row["id"]

    @_db_locked
    def update_hh(self, vacancy_id: str, **fields: Any) -> None:
        self._update("hh_applications", _HH_UPDATABLE, vacancy_id, fields,
                     key_col="vacancy_id")

    @_db_locked
    def hh_reopen_for_manual_apply(self, vacancy_id: str, run_id: str) -> bool:
        cur = self.conn.execute(
            "UPDATE hh_applications SET status='drafted', skip_reason=NULL, last_recommended_run=? "
            "WHERE vacancy_id=? AND status IN ('found','failed','matched','deferred','declined','skipped') "
            "AND NOT (status='skipped' AND COALESCE(skip_reason,'')='уже откликались')",
            (run_id, vacancy_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    @_db_locked
    def hh_update_pre_send(self, vacancy_id: str, **fields: Any) -> bool:
        """Do not overwrite a user's decision or a started/completed application."""
        values = {k: v for k, v in fields.items() if k in _HH_UPDATABLE}
        if not values:
            return False
        columns = ", ".join(f"{col}=?" for col in values)
        cur = self.conn.execute(
            f"UPDATE hh_applications SET {columns} WHERE vacancy_id=? "
            "AND status IN ('found','failed','matched','drafted')",
            (*values.values(), vacancy_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    @_db_locked
    def hh_set_apply_status(self, vacancy_id: str, status: str) -> bool:
        """Perform a legal conditional HH apply transition; return whether it won the race."""
        if status == "submitting":
            allowed = ("matched", "drafted")
        elif status == "drafted":
            allowed = ("submitting",)
        else:
            raise ValueError(f"Unsupported HH apply transition: {status}")
        marks = ",".join("?" for _ in allowed)
        cur = self.conn.execute(
            f"UPDATE hh_applications SET status=? WHERE vacancy_id=? AND status IN ({marks})",
            (status, vacancy_id, *allowed),
        )
        self.conn.commit()
        return cur.rowcount == 1

    @_db_locked
    def hh_save_cover_draft(self, vacancy_id: str, cover_letter: str, variant: str | None = None,
                            profile_key: str | None = None) -> bool:
        cur = self.conn.execute(
            "UPDATE hh_applications SET cover_letter=?, bot_draft=?, letter_variant=?, letter_profile=?, status='drafted' "
            "WHERE vacancy_id=? AND status IN ('matched','drafted','deferred')",
            (cover_letter, cover_letter, variant, profile_key, vacancy_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    @_db_locked
    def hh_begin_apply(self, vacancy_id: str, run_id: str) -> bool:
        """Durably record the owner's pre-send intent before removing the card buttons."""
        cur = self.conn.execute(
            "UPDATE hh_applications SET status='drafted', last_recommended_run=? "
            "WHERE vacancy_id=? AND status='matched'", (run_id, vacancy_id))
        self.conn.commit()
        return cur.rowcount == 1

    @_db_locked
    def hh_defer_if_matched(self, vacancy_id: str) -> bool:
        """Defer only matched cards; drafted means an apply dialog is already in flight.

        Deferring a drafted card could be overwritten by hh_save_cover_draft and sent.
        """
        cur = self.conn.execute(
            "UPDATE hh_applications SET status='deferred', skip_reason='отложено владельцем' "
            "WHERE vacancy_id=? AND status='matched'", (vacancy_id,))
        self.conn.commit()
        return cur.rowcount == 1

    @_db_locked
    def hh_decline_if_pre_send(self, vacancy_id: str) -> bool:
        """Decline only if no external submission has started or completed."""
        cur = self.conn.execute(
            "UPDATE hh_applications SET status='declined', skip_reason=? "
            "WHERE vacancy_id=? AND status IN ('found','failed','matched','drafted','deferred')",
            ("не интересно (владелец)", vacancy_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    @_db_locked
    def hh_decline_if_needs_manual(self, vacancy_id: str) -> bool:
        cur = self.conn.execute(
            "UPDATE hh_applications SET status='declined', skip_reason=? "
            "WHERE vacancy_id=? AND status='needs_manual'",
            ("не интересно (владелец)", vacancy_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    @_db_locked
    def hh_mark_manual_if_needs_manual(self, vacancy_id: str) -> bool:
        cur = self.conn.execute(
            "UPDATE hh_applications SET status='sent', skip_reason=NULL, "
            "sent_at=COALESCE(sent_at, ?), applied_by='manual' "
            "WHERE vacancy_id=? AND status='needs_manual'",
            (utcnow_iso(), vacancy_id),
        )
        self.conn.commit()
        return cur.rowcount == 1

    @_db_locked
    def hh_requeue_if_needs_manual(self, vacancy_id: str) -> bool:
        """Return a needs_manual vacancy to 'matched' so apply_single can retry it."""
        cur = self.conn.execute(
            "UPDATE hh_applications SET status='matched', skip_reason=NULL "
            "WHERE vacancy_id=? AND status='needs_manual'",
            (vacancy_id,),
        )
        self.conn.commit()
        return cur.rowcount == 1

    @_db_locked
    def hh_restore_needs_manual(self, vacancy_id: str, skip_reason: str | None,
                                from_statuses: tuple[str, ...]) -> bool:
        """Вернуть вакансию в needs_manual с прежней причиной после неудачного повтора; только из from_statuses."""
        if not from_statuses:
            return False
        marks = ",".join("?" for _ in from_statuses)
        cur = self.conn.execute(
            f"UPDATE hh_applications SET status='needs_manual', skip_reason=? "
            f"WHERE vacancy_id=? AND status IN ({marks})",
            (skip_reason, vacancy_id, *from_statuses),
        )
        self.conn.commit()
        return cur.rowcount == 1

    @_db_locked
    def _hh_sent_count_since(self, since_iso: str, origin_pred: str) -> int:
        """Счётчик HH-откликов status='sent' с момента, с фикс-предикатом по origin
        (литерал из кода, без пользовательского ввода — как extra в funnel)."""
        row = self.conn.execute(
            f"SELECT COUNT(*) AS c FROM hh_applications "
            f"WHERE status='sent' AND sent_at >= ? AND {origin_pred}", (since_iso,)
        ).fetchone()
        return row["c"]

    @_db_locked
    def hh_sent_since(self, since_iso: str) -> int:
        """Отклики БОТА с момента (для дневной квоты). Ручные (applied_by='manual') НЕ в квоте.
        Fail-safe: неизвестное origin (NULL) считаем за бота — анти-бан-лимит не должен
        обходиться молча (класс B: ambiguous → в сторону безопасности, не fail-open)."""
        return self._hh_sent_count_since(since_iso, "(applied_by='bot' OR applied_by IS NULL)")

    @_db_locked
    def hh_manual_since(self, since_iso: str) -> int:
        """Ручные отклики пользователя на HH с момента (учитываются отдельно, не в квоту)."""
        return self._hh_sent_count_since(since_iso, "applied_by='manual'")

    # ---------------- Часть 4: linkedin_actions ----------------
    @_db_locked
    def li_seen(self, kind: str, target_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM linkedin_actions WHERE kind=? AND target_id=?",
            (kind, target_id),
        ).fetchone()
        return row is not None

    @_db_locked
    def add_li(self, kind: str, target_id: str, text: str = "",
               status: str = "drafted") -> int:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO linkedin_actions"
            "(kind, target_id, text, status, created_at) VALUES (?,?,?,?,?)",
            (kind, target_id, text, status, utcnow_iso()),
        )
        self.conn.commit()
        return cur.lastrowid or 0

    @_db_locked
    def li_sent_since(self, kind: str, since_iso: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM linkedin_actions "
            "WHERE kind=? AND status='sent' AND sent_at >= ?", (kind, since_iso)
        ).fetchone()
        return row["c"]

    # ---------------- Discovery: discovered_channels ----------------
    @_db_locked
    def candidate_exists(self, username: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM discovered_channels WHERE username=?", (username.lower(),)
        ).fetchone()
        return row is not None

    @_db_locked
    def discovery_screen_resolves_since(self, since_iso: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM action_log WHERE module='discovery' "
            "AND action='screen_resolve' AND ts>=?", (since_iso,)
        ).fetchone()
        return row["c"]

    @_db_locked
    def record_resolve_failure(self, username: str, detail: str | None = None) -> int:
        """Записать transient-сбой резолва юзернейма кандидата (action_log, без миграции) и вернуть
        число сбоев ПОСЛЕ последнего успешного резолва (#178)."""
        self.conn.execute(
            "INSERT INTO action_log(ts, module, action, target, result, detail) "
            "VALUES (?,?,?,?,?,?)",
            (utcnow_iso(), "discovery", "resolve_fail", username, "event", detail))
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM action_log WHERE module='discovery' "
            "AND action='resolve_fail' AND target=? AND id > COALESCE("
            "(SELECT MAX(id) FROM action_log WHERE module='discovery' "
            "AND action='resolve_ok' AND target=?), 0)", (username, username)).fetchone()
        self.conn.commit()
        return row["c"]

    @_db_locked
    def reset_resolve_failures(self, username: str) -> None:
        """Успешный резолв: отметка `resolve_ok` — только если есть несброшенные сбои (без раздувания журнала)."""
        self.conn.execute(
            "INSERT INTO action_log(ts, module, action, target, result, detail) "
            "SELECT ?, 'discovery', 'resolve_ok', ?, 'event', NULL WHERE EXISTS("
            "SELECT 1 FROM action_log WHERE module='discovery' AND action='resolve_fail' "
            "AND target=? AND id > COALESCE((SELECT MAX(id) FROM action_log "
            "WHERE module='discovery' AND action='resolve_ok' AND target=?), 0))",
            (utcnow_iso(), username, username, username))
        self.conn.commit()

    @_db_locked
    def reserve_discovery_screen_resolve(self, since_iso: str, daily_cap: int,
                                         username: str) -> tuple[bool, int]:
        """Atomically reserve one persistent candidate-screen resolve from today's budget."""
        used = self.discovery_screen_resolves_since(since_iso)
        if used >= daily_cap:
            return False, used
        self.conn.execute(
            "INSERT INTO action_log(ts, module, action, target, result, detail) "
            "VALUES (?,?,?,?,?,?)",
            (utcnow_iso(), "discovery", "screen_resolve", username, "started", "daily budget"),
        )
        self.conn.commit()
        return True, used + 1

    @_db_locked
    def release_discovery_screen_resolve(self, username: str) -> None:
        """Вернуть резерв `reserve_discovery_screen_resolve` (гейт отказал до сети): удалить последнюю `started`-запись кандидата."""
        self.conn.execute(
            "DELETE FROM action_log WHERE id=(SELECT MAX(id) FROM action_log WHERE module='discovery' "
            "AND action='screen_resolve' AND target=? AND result='started')", (username,))
        self.conn.commit()

    @_db_locked
    def discovery_auto_add_count_since(self, since_iso: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM action_log WHERE module='discovery' "
            "AND action='auto_add' AND ts>=?", (since_iso,)
        ).fetchone()
        return row["c"]

    @_db_locked
    def discovery_health_counts(self, since: str, until: str) -> dict:
        """Bounded daily aggregates; an add event is listener registration, not a join proof."""
        actions = {r["action"]: r["n"] for r in self.conn.execute(
            "SELECT action, COUNT(*) n FROM action_log WHERE module='discovery' "
            "AND ts>=? AND ts<? GROUP BY action", (since, until))}
        new = self.conn.execute("SELECT COUNT(*) FROM discovered_channels "
                                "WHERE first_seen>=? AND first_seen<?", (since, until)).fetchone()[0]
        screened = self.conn.execute("SELECT COUNT(*) FROM discovered_channels "
            "WHERE screened_at>=? AND screened_at<?", (since, until)).fetchone()[0]
        return {"new": new, "screened": screened, "resolves": actions.get("screen_resolve", 0),
                "auto_added": actions.get("auto_add", 0), "manual_added": actions.get("add_channel", 0),
                "queued": self.count_candidates("candidate"),
                "ready": self.count_candidates_by_tier("auto"),
                "review": self.count_candidates_by_tier("review")}

    @_db_locked
    def tg_channel_activity(self, source_channel: str) -> tuple[str | None, str | None]:
        row = self.conn.execute(
            "SELECT MIN(created_at) AS first_seen, "
            "MAX(CASE WHEN relevance='relevant' OR status='digested' "
            "THEN created_at END) AS last_relevant "
            "FROM tg_vacancies WHERE is_test=0 AND source_channel=?", (source_channel,)
        ).fetchone()
        return row["first_seen"], row["last_relevant"]

    @_db_locked
    def tg_recent_texts_by_source(self, since: str) -> dict[str, list[tuple[str, str]]]:
        """Return non-test TG posts since the cutoff, grouped by source."""
        result = {}
        for source, published_at, text in self.conn.execute(
                "SELECT source_channel, COALESCE(published_at, created_at), text FROM tg_vacancies "
                "WHERE is_test=0 AND COALESCE(published_at, created_at)>=?", (since,)):
            result.setdefault(source, []).append((published_at, text))
        return result

    @_db_locked
    def action_log_milestones(self, limit: int = 6) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT ts, detail FROM action_log WHERE module='core' "
            "AND action IN ('version','iter') ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()

    @_db_locked
    def last_version_milestone(self) -> str | None:
        row = self.conn.execute(
            "SELECT detail FROM action_log WHERE module='core' AND action='version' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return row["detail"] if row else None

    @_db_locked
    def add_candidate(self, username: str, source: str, title: str | None = None,
                      subscribers: int | None = None, seen_in: str | None = None,
                      channel_id: int | None = None, access_hash: int | None = None) -> bool:
        """Добавить кандидата. Возвращает True, если это новый (не дубль)."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO discovered_channels"
            "(username, title, subscribers, source, status, seen_in, first_seen, channel_id, access_hash) "
            "VALUES (?,?,?,?, 'candidate', ?, ?, ?, ?)",
            (username.lower(), title, subscribers, source, seen_in, utcnow_iso(),
             channel_id, access_hash),
        )
        if cur.rowcount == 0 and channel_id is not None and access_hash is not None:
            self.conn.execute(
                "UPDATE discovered_channels SET channel_id=?, access_hash=? "
                "WHERE username=? AND peer_rejected_at IS NULL "
                "AND (channel_id IS NULL OR access_hash IS NULL)",
                (channel_id, access_hash, username.lower()),
            )
        self.conn.commit()
        return cur.rowcount > 0

    @_db_locked
    def update_candidate(self, username: str, **fields: Any) -> None:
        self._update("discovered_channels", _DC_UPDATABLE, username.lower(), fields,
                     key_col="username")

    @_db_locked
    def get_candidates(self, status: str | None = None, limit: int = 200) -> list:
        if status:
            return self.conn.execute(
                "SELECT * FROM discovered_channels WHERE status=? "
                "ORDER BY relevance_rate DESC, subscribers DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        return self.conn.execute(
            "SELECT * FROM discovered_channels "
            "ORDER BY relevance_rate DESC LIMIT ?", (limit,),
        ).fetchall()

    @_db_locked
    def count_candidates(self, status: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM discovered_channels WHERE status=?", (status,)
        ).fetchone()
        return row["c"]

    @_db_locked
    def get_screen_candidates(self, hash_limit: int, resolve_limit: int) -> list:
        """Return bounded batches with cached peers first, followed by username fallbacks."""
        rows = []
        for predicate, limit, ordering in (
            ("channel_id IS NOT NULL AND access_hash IS NOT NULL", hash_limit,
             "screened_at IS NOT NULL, screened_at ASC, first_seen ASC"),
            ("channel_id IS NULL OR access_hash IS NULL", resolve_limit,
             f"{_LAST_RESOLVE_FAIL} IS NOT NULL, {_LAST_RESOLVE_FAIL} ASC, "
             "relevance_rate DESC, subscribers DESC"),
        ):
            rows.extend(self.conn.execute(
                f"SELECT * FROM discovered_channels WHERE status='candidate' AND ({predicate}) "
                f"ORDER BY {ordering} LIMIT ?", (limit,),
            ).fetchall())
        return rows

    @_db_locked
    def get_candidates_by_tier(self, tier: str, limit: int = 500) -> list:
        """Просвеченные кандидаты заданного тира (Discovery v2), лучшие по ценности первыми.
        По value_score (не по relevance_rate) и без жёсткого cap top-200 — чтобы ценные
        каналы с низкой плотностью не терялись за границей выборки."""
        return self.conn.execute(
            "SELECT * FROM discovered_channels WHERE status='screened' AND tier=? "
            "ORDER BY value_score DESC LIMIT ?", (tier, limit)
        ).fetchall()

    @_db_locked
    def count_candidates_by_tier(self, tier: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM discovered_channels WHERE status='screened' AND tier=?",
            (tier,)
        ).fetchone()
        return row["c"]

    @_db_locked
    def discovery_untyped_screened(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT username, title, relevant_posts, screened_posts, relevance_rate, subscribers "
            "FROM discovered_channels WHERE status='screened' AND tier IS NULL"
        ).fetchall()

    # ---------------- метрики ----------------
    @_db_locked
    def _count(self, table: str, extra: str, since: str, until: str, *,
               column: str = "created_at", all_time: bool = False) -> int:
        sql = f"SELECT COUNT(*) AS c FROM {table} WHERE 1=1"
        if not all_time:
            sql += f" AND {column}>=? AND {column}<?"
        if table == "tg_vacancies":
            sql += " AND is_test=0"
        if extra:
            sql += " AND " + extra
        return self.conn.execute(sql, () if all_time else (since, until)).fetchone()["c"]

    @_db_locked
    def letter_variant_stats(self) -> list[dict]:
        from core.letter_pairs import was_edited

        rows = self.conn.execute(
            "SELECT letter_variant, bot_draft, cover_letter AS final, outcome FROM hh_applications "
            "WHERE status='sent' AND applied_by='bot' AND COALESCE(letter_variant,'') <> 'undelivered' UNION ALL "
            "SELECT letter_variant, bot_draft, outreach_text AS final, outcome FROM tg_vacancies "
            "WHERE is_test=0 AND outreach_status='sent' AND outreach_by='bot' AND COALESCE(letter_variant,'') <> 'undelivered'"
        ).fetchall()
        grouped = {}
        for row in rows:
            variant = row['letter_variant']
            stats = grouped.setdefault(variant, dict(variant=variant, sent=0, edited=0, with_pair=0,
                replied=0, interviews=0, edited_sent=0, edited_interviews=0,
                unedited_sent=0, unedited_interviews=0))
            stats['sent'] += 1
            interview = row['outcome'] in ('interview', 'offer')
            stats['replied'] += row['outcome'] in ('reply', 'interview', 'offer')
            stats['interviews'] += interview
            edited = was_edited(row['bot_draft'], row['final'])
            if edited is not None:
                stats['with_pair'] += 1
                stats['edited'] += edited
                prefix = 'edited' if edited else 'unedited'
                stats[prefix + '_sent'] += 1
                stats[prefix + '_interviews'] += interview
        return list(grouped.values())

    @_db_locked
    def edited_letter_rows(self, since: str | None = None, *, include_unprofiled: bool = False) -> list[dict]:
        """Sent bot letters with a draft, a final text and the profile they were written on (#190 Ч3).

        Rows `{profile_key, sent_at, bot_draft, final}`, oldest first; `since` (send time, exclusive) is filtered in SQL;
        all profiles come together (#193: the voice is one per person). Letters without `letter_profile` are left out (the profile is never guessed) unless
        `include_unprofiled` (smoke on old data: they come with an empty `profile_key`). Whether a pair was really edited
        is decided by `core.voice_learning.edited_pairs`.
        """
        conds = []
        if not include_unprofiled:
            conds.append("COALESCE(letter_profile,'')<>''")
        hh_where = "".join(f" AND {c}" for c in conds)
        tg_where = hh_where
        hh_args, tg_args = [], []
        if since:
            hh_where += " AND sent_at>?"
            tg_where += " AND outreach_sent_at>?"
            hh_args.append(since)
            tg_args.append(since)
        rows = self.conn.execute(
            "SELECT COALESCE(letter_profile,'') AS profile_key, sent_at, bot_draft, cover_letter AS final "
            "FROM hh_applications WHERE status='sent' AND applied_by='bot' AND sent_at IS NOT NULL "
            f"AND COALESCE(letter_variant,'')<>'undelivered'{hh_where} UNION ALL "
            "SELECT COALESCE(letter_profile,''), outreach_sent_at, bot_draft, outreach_text FROM tg_vacancies "
            "WHERE is_test=0 AND outreach_status='sent' AND outreach_by='bot' AND outreach_sent_at IS NOT NULL "
            f"AND COALESCE(letter_variant,'')<>'undelivered'{tg_where} ORDER BY 2",
            [*hh_args, *tg_args]).fetchall()
        return [dict(r) for r in rows]

    @_db_locked
    def funnel(self, since_iso: str, until_iso: str, *, all_time: bool = False) -> dict:
        """Count discovery by created_at, sends by sent_at/outreach_sent_at,
        Habr/LinkedIn applications by updated_at, and outcomes by outcome_at.
        TG feedback uses feedback_at; untimed declines count only with all_time.
        Action errors use ts. All windows are half-open UTC intervals.
        """
        s, u = since_iso, until_iso
        tg = {
            "seen": self._count("tg_vacancies", "", s, u),
            "relevant": self._count("tg_vacancies", "status='digested'", s, u),
            "duplicate": self._count("tg_vacancies", "status='duplicate'", s, u),
            "rejected": self._count("tg_vacancies", "relevance='rejected'", s, u),
            "error": self._count("tg_vacancies", "relevance='error'", s, u),
            "declined": self._count("tg_vacancies", "user_feedback='disliked'", s, u, column="feedback_at"),
        }
        if all_time:
            tg["declined"] += self._count("tg_vacancies", "outreach_status='declined' AND user_feedback IS NULL", s, u, all_time=True)
        hh = {
            "scanned": self._count("hh_applications", "", s, u),
            "below": self._count("hh_applications",
                                 "status='skipped' AND skip_reason LIKE '%<%'", s, u),
            "matched": self._count("hh_applications",
                                   "status IN ('matched','needs_manual','drafted','deferred','declined','sent')", s, u),
            "sent": self._count("hh_applications", "status='sent'", s, u, column="sent_at", all_time=all_time),
            "dry": self._count("hh_applications", "status='drafted'", s, u),
            "declined": self._count("hh_applications", "status='declined'", s, u),
            "deferred": self._count("hh_applications", "status='deferred'", s, u),
        }
        sources = {}
        for source in ("habr", "linkedin"):
            table = f"{source}_vacancies"
            sources[source] = {
                "seen": self._count(table, "", s, u),
                "matched": self._count(table, "status IN ('matched','deferred','applied','declined')", s, u),
                "applied": self._count(table, "status='applied'", s, u, column="updated_at", all_time=all_time),
            }
        habr_applied, linkedin_applied = sources["habr"]["applied"], sources["linkedin"]["applied"]
        tg_sent = self._count("tg_vacancies", "outreach_status='sent'", s, u, column="outreach_sent_at", all_time=all_time)
        applied = hh["sent"] + tg_sent + habr_applied + linkedin_applied
        outcomes = {}
        for val in ("reply", "interview", "offer", "reject", "viewed"):
            outcomes[val] = (self._count("hh_applications", f"outcome='{val}'", s, u, column="outcome_at", all_time=all_time)
                             + self._count("tg_vacancies", f"outcome='{val}'", s, u, column="outcome_at", all_time=all_time)
                             + self._count("habr_vacancies", f"outcome='{val}'", s, u, column="outcome_at", all_time=all_time)
                             + self._count("linkedin_vacancies", f"outcome='{val}'", s, u, column="outcome_at", all_time=all_time))
        replied = outcomes["reply"] + outcomes["interview"] + outcomes["offer"]
        errors = self._count("action_log", "result='error'", s, u, column="ts")
        shown_hh = self._count("hh_applications", "(recommendation_delivered_at IS NOT NULL OR status IN ('matched','needs_manual','drafted','deferred','declined','sent') OR applied_by='bot')", s, u)
        shown = {"tg": tg["relevant"], "hh": shown_hh,
                 "habr": sources["habr"]["matched"], "linkedin": sources["linkedin"]["matched"]}
        shown["total"] = sum(shown.values())
        applied_by = {
            "bot": self._count("hh_applications", "status='sent' AND applied_by='bot'", s, u, column="sent_at", all_time=all_time),
            "manual": self._count("hh_applications", "status='sent' AND COALESCE(applied_by,'manual')<>'bot'", s, u, column="sent_at", all_time=all_time),
            "tg": tg_sent,
            "tg_manual": self._count("tg_vacancies", "outreach_status='sent' AND outreach_by='manual'", s, u, column="outreach_sent_at", all_time=all_time),
            "habr": habr_applied,
            "linkedin": linkedin_applied,
        }
        return {"tg": tg, "hh": hh, **sources, "applied": applied, "replied": replied,
                "outcomes": outcomes, "errors": errors, "shown": shown, "applied_by": applied_by,
                "interviews": outcomes["interview"] + outcomes["offer"],
                "rejects": outcomes["reject"], "viewed": outcomes["viewed"],
                "invites": {key: self._count("hh_applications", f"outcome='{value}'", s, u, column="outcome_at", all_time=all_time)
                            for key, value in (("pending", "invite_pending"), ("form", "invite_form"),
                                               ("auto", "invite_auto"))}}

    @_db_locked
    def interviews_since(self, since_iso: str, until_iso: str) -> dict:
        """Count current interview and offer outcomes by outcome time in [since, until)."""
        row = self.conn.execute(
            "SELECT COUNT(*) AS interviews, COALESCE(SUM(outcome='offer'), 0) AS offers FROM ("
            "SELECT outcome FROM hh_applications WHERE outcome IN ('interview','offer') AND outcome_at>=? AND outcome_at<? "
            "UNION ALL SELECT outcome FROM tg_vacancies WHERE is_test=0 AND outcome IN ('interview','offer') AND outcome_at>=? AND outcome_at<? "
            "UNION ALL SELECT outcome FROM habr_vacancies WHERE outcome IN ('interview','offer') AND outcome_at>=? AND outcome_at<? "
            "UNION ALL SELECT outcome FROM linkedin_vacancies WHERE outcome IN ('interview','offer') AND outcome_at>=? AND outcome_at<?)",
            (since_iso, until_iso, since_iso, until_iso, since_iso, until_iso, since_iso, until_iso)).fetchone()
        return {"interviews": row["interviews"], "offers": row["offers"]}

    @_db_locked
    def no_reaction(self, cutoff_iso: str, since_iso: str = "") -> dict:
        """Count old unhandled recommendations and unanswered applications."""
        tg_where = ("is_test=0 AND status='digested' AND user_feedback IS NULL AND outcome IS NULL "
                    "AND (outreach_status IS NULL OR outreach_status IN ('pending','no_contact','needs_manual')) "
                    "AND created_at < ?")
        tg_params = (cutoff_iso,)
        if since_iso:
            tg_where += " AND created_at >= ?"
            tg_params += (since_iso,)
        def count(sql: str) -> int:
            return self.conn.execute(sql, (cutoff_iso,)).fetchone()[0]
        tg_row = self.conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(CASE WHEN apply_method='none' OR apply_method='phone' OR outreach_status='no_contact' OR "
            "(apply_method='telegram' AND COALESCE(recruiter_contact,'')='') THEN 1 ELSE 0 END), 0) "
            "FROM tg_vacancies WHERE " + tg_where, tg_params).fetchone()
        tg, no_contact = tg_row
        hh = count("SELECT COUNT(*) FROM hh_applications WHERE status IN ('matched','needs_manual','drafted') AND created_at < ?")
        silence = self.conn.execute(
            "SELECT (SELECT COUNT(*) FROM hh_applications WHERE status='sent' AND (outcome IS NULL OR outcome='viewed') AND sent_at < ?) + "
            "(SELECT COUNT(*) FROM tg_vacancies WHERE is_test=0 AND outreach_status='sent' AND (outcome IS NULL OR outcome='viewed') AND outreach_sent_at < ?)",
            (cutoff_iso, cutoff_iso)).fetchone()[0]
        return {"tg": tg, "tg_no_contact": no_contact, "hh": hh, "silence": silence, "total": tg + hh}

    @_db_locked
    def daily_summary_counts(self, since_iso: str, until_iso: str) -> dict:
        s, u = since_iso, until_iso
        def count(sql, params=(s, u)):
            return self.conn.execute(sql, params).fetchone()[0]

        result = {
            "hh_sent_bot": count("SELECT COUNT(*) FROM hh_applications WHERE status='sent' AND applied_by='bot' AND sent_at>=? AND sent_at<?"),
            "hh_sent_manual": count("SELECT COUNT(*) FROM hh_applications WHERE status='sent' AND COALESCE(applied_by,'')<>'bot' AND sent_at>=? AND sent_at<?"),
            "tg_email": count("SELECT COUNT(*) FROM tg_vacancies WHERE is_test=0 AND outreach_status='sent' AND apply_method='email' AND outreach_sent_at>=? AND outreach_sent_at<?"),
            "tg_dm": count("SELECT COUNT(*) FROM tg_vacancies WHERE is_test=0 AND outreach_status='sent' AND COALESCE(apply_method,'')<>'email' AND NOT (COALESCE(outreach_by,'')='manual' AND COALESCE(apply_method,'') IN ('site','linkedin','hh')) AND outreach_sent_at>=? AND outreach_sent_at<?"),
            "ext_manual": count("SELECT (SELECT COUNT(*) FROM tg_vacancies WHERE is_test=0 AND outreach_status='sent' AND outreach_by='manual' AND apply_method IN ('site','linkedin','hh') AND outreach_sent_at>=? AND outreach_sent_at<?) + (SELECT COUNT(*) FROM habr_vacancies WHERE status='applied' AND updated_at>=? AND updated_at<?) + (SELECT COUNT(*) FROM linkedin_vacancies WHERE status='applied' AND updated_at>=? AND updated_at<?)", (s, u, s, u, s, u)),
            "deferred": count("SELECT (SELECT COUNT(*) FROM hh_applications WHERE status='deferred') + (SELECT COUNT(*) FROM tg_vacancies WHERE is_test=0 AND outreach_status='deferred') + (SELECT COUNT(*) FROM habr_vacancies WHERE status='deferred') + (SELECT COUNT(*) FROM linkedin_vacancies WHERE status='deferred')", ()),
            "needs_manual": count("SELECT (SELECT COUNT(*) FROM hh_applications WHERE status='needs_manual') + (SELECT COUNT(*) FROM tg_vacancies WHERE is_test=0 AND outreach_status='needs_manual')", ()),
            "linkedin_seen": count("SELECT COUNT(*) FROM linkedin_vacancies WHERE created_at>=? AND created_at<?"),
            "linkedin_matched": count("SELECT COUNT(*) FROM linkedin_vacancies WHERE status IN ('matched','deferred','applied','declined') AND created_at>=? AND created_at<?"),
            "habr_seen": count("SELECT COUNT(*) FROM habr_vacancies WHERE created_at>=? AND created_at<?"),
            "habr_matched": count("SELECT COUNT(*) FROM habr_vacancies WHERE status IN ('matched','deferred','applied','declined') AND created_at>=? AND created_at<?"),
        }
        result["outcomes"] = {outcome: count(
            "SELECT (SELECT COUNT(*) FROM hh_applications WHERE outcome=? AND outcome_at>=? AND outcome_at<?) + "
            "(SELECT COUNT(*) FROM tg_vacancies WHERE is_test=0 AND outcome=? AND outcome_at>=? AND outcome_at<?) + "
            "(SELECT COUNT(*) FROM habr_vacancies WHERE outcome=? AND outcome_at>=? AND outcome_at<?) + "
            "(SELECT COUNT(*) FROM linkedin_vacancies WHERE outcome=? AND outcome_at>=? AND outcome_at<?)",
            (outcome, s, u, outcome, s, u, outcome, s, u, outcome, s, u))
            for outcome in ("reply", "interview", "offer", "reject", "viewed")}
        result["new_channels"] = {
            "discovery": count("SELECT COUNT(*) FROM action_log WHERE module='discovery' AND action IN ('add_channel','auto_add') AND ts>=? AND ts<?"),
            "hashtag": count("SELECT COUNT(*) FROM action_log WHERE module='tg_hashtag' AND action='enqueue' AND ts>=? AND ts<?"),
            "onboarded": count("SELECT COUNT(*) FROM channel_onboard WHERE done_at>=? AND done_at<?"),
        }
        result["profile_scores"] = [row[0] for row in self.conn.execute(
            "SELECT match_scores FROM tg_vacancies WHERE is_test=0 AND status='digested' AND created_at>=? AND created_at<? "
            "UNION ALL SELECT match_scores FROM hh_applications WHERE status IN ('matched','needs_manual','drafted','deferred','declined','sent') AND created_at>=? AND created_at<?", (s, u, s, u))]
        result["habr_best_keys"] = [row[0] for row in self.conn.execute(
            "SELECT best_key FROM habr_vacancies WHERE status IN ('matched','deferred','applied','declined') AND created_at>=? AND created_at<?", (s, u))]
        result["linkedin_best_keys"] = [row[0] for row in self.conn.execute(
            "SELECT best_key FROM linkedin_vacancies WHERE status IN ('matched','deferred','applied','declined') AND created_at>=? AND created_at<?", (s, u))]
        return result

    @_db_locked
    def no_reaction_items(self, cutoff_iso: str, since_iso: str = "", limit: int = 15) -> list[dict]:
        sql = ("SELECT * FROM (SELECT 'tg' AS source, id, COALESCE(text,'') AS title, NULL AS company, apply_url AS url, created_at, match_score, NULL AS vacancy_id "
               "FROM tg_vacancies WHERE is_test=0 AND status='digested' AND user_feedback IS NULL AND outcome IS NULL "
               "AND (outreach_status IS NULL OR outreach_status IN ('pending','no_contact','needs_manual')) AND created_at < ?")
        params = [cutoff_iso]
        if since_iso:
            sql += " AND created_at >= ?"
            params.append(since_iso)
        sql += (" UNION ALL SELECT 'hh' AS source, id, title, company, url, created_at, match_score, vacancy_id FROM hh_applications "
                "WHERE status IN ('matched','needs_manual','drafted') AND created_at < ?) "
                "ORDER BY (match_score IS NULL), match_score DESC, created_at DESC LIMIT ?")
        params.extend((cutoff_iso, max(0, limit)))
        items = [dict(row) for row in self.conn.execute(sql, params)]
        for item in items:
            if item['source'] == 'tg':
                item['title'] = next((line.strip()[:80] for line in item['title'].splitlines() if line.strip()), '(без текста)')
        return items

    @_db_locked
    def save_daily_metric(self, date: str, version: str, data_json: str) -> None:
        self.conn.execute(
            "INSERT INTO metrics_daily(date, version, data, created_at) VALUES(?,?,?,?) "
            "ON CONFLICT(date) DO UPDATE SET version=excluded.version, "
            "data=excluded.data, created_at=excluded.created_at",
            (date, version, data_json, utcnow_iso()))
        self.conn.commit()

    @_db_locked
    def alert_active(self, code: str) -> bool:
        row = self.conn.execute(
            "SELECT action FROM action_log WHERE module='alerts' AND target=? "
            "ORDER BY id DESC LIMIT 1", (code,)).fetchone()
        return bool(row and row["action"] == "sent")

    @_db_locked
    def get_daily_metrics(self, limit: int = 14) -> list:
        return self.conn.execute(
            "SELECT date, version, data FROM metrics_daily ORDER BY date DESC LIMIT ?",
            (limit,)).fetchall()

    @_db_locked
    def hh_set_invite_pending(self, vacancy_id: str, expected_prev: str | None) -> bool:
        cur = self.conn.execute(
            "UPDATE hh_applications SET outcome='invite_pending', outcome_at=? WHERE vacancy_id=? "
            "AND outcome IS ? AND (outcome IS NULL OR outcome NOT IN ('invite_pending','interview','invite_form','invite_auto'))",
            (utcnow_iso(), vacancy_id, expected_prev))
        self.conn.commit()
        return bool(cur.rowcount)

    @_db_locked
    def hh_confirm_invite(self, vacancy_id: str, outcome: str) -> tuple[str, str | None]:
        if outcome not in ('interview', 'invite_form', 'invite_auto'):
            raise ValueError('invalid invite outcome')
        cur = self.conn.execute(
            "UPDATE hh_applications SET outcome=?, outcome_at=? WHERE vacancy_id=? "
            "AND outcome IN ('invite_pending','interview','invite_form','invite_auto') AND outcome<>?",
            (outcome, utcnow_iso(), vacancy_id, outcome))
        if cur.rowcount:
            self.conn.commit()
            return 'changed', outcome
        row = self.conn.execute("SELECT outcome FROM hh_applications WHERE vacancy_id=?", (vacancy_id,)).fetchone()
        if row is None:
            return 'missing', None
        return ('same' if row['outcome'] == outcome else 'locked'), row['outcome']

    @_db_locked
    def hh_pending_invites(self, limit: int = 20) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT vacancy_id,title,company,url,outcome_at FROM hh_applications "
                                 "WHERE outcome='invite_pending' ORDER BY outcome_at LIMIT ?", (limit,)).fetchall()

    @_db_locked
    def hh_pending_invites_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM hh_applications WHERE outcome='invite_pending'").fetchone()[0]

    @_db_locked
    def invite_counts(self) -> dict:
        row = self.conn.execute("SELECT COUNT(*) FILTER (WHERE outcome='invite_pending'), "
                                "COUNT(*) FILTER (WHERE outcome='invite_form'), "
                                "COUNT(*) FILTER (WHERE outcome='invite_auto') FROM hh_applications").fetchone()
        return dict(zip(('pending', 'form', 'auto'), row, strict=True))

    @_db_locked
    def mark_outcome(self, vac_id: str, outcome: str) -> str:
        """Отметить исход по id: HH vacancy_id, числовой id строки TG, 'habr:<habr_id>'
        или 'li:<linkedin_id>' (#145). Префикс строго адресует свой источник, голый
        id — только HH/TG (числовые id источников пересекаются). -> 'hh'/'tg'/'habr'/'linkedin'/''"""
        now = utcnow_iso()
        for prefix, table, column in (("habr:", "habr_vacancies", "habr_id"),
                                      ("li:", "linkedin_vacancies", "linkedin_id")):
            if vac_id.startswith(prefix):
                cur = self.conn.execute(
                    f"UPDATE {table} SET outcome=?, outcome_at=? WHERE {column}=?",
                    (outcome, now, vac_id[len(prefix):]))
                if cur.rowcount:
                    self.conn.commit()
                    return "habr" if table == "habr_vacancies" else "linkedin"
                return ""
        cur = self.conn.execute(
            "UPDATE hh_applications SET outcome=?, outcome_at=? WHERE vacancy_id=?",
            (outcome, now, vac_id))
        if cur.rowcount:
            self.conn.commit()
            return "hh"
        try:
            cur = self.conn.execute(
                "UPDATE tg_vacancies SET outcome=?, outcome_at=? WHERE id=?",
                (outcome, now, int(vac_id)))
            if cur.rowcount:
                self.conn.commit()
                return "tg"
        except (ValueError, TypeError):
            pass
        return ""

    @_db_locked
    def clear_hh_outcome(self, vacancy_id: str) -> bool:
        """Clear a stale outcome when HH explicitly shows that a response is pending."""
        cur = self.conn.execute(
            "UPDATE hh_applications SET outcome=NULL, outcome_at=? WHERE vacancy_id=?",
            (utcnow_iso(), vacancy_id))
        if cur.rowcount:
            self.conn.commit()
            return True
        return False

    @_db_locked
    def mark_applied(self, vac_id: str, source: str = "manual") -> str:
        """Отметить отклик (чтобы попал в воронку). -> 'hh'/'tg'/''.
        НЕ перезатирает уже проставленные sent_at/applied_by: бот ставит их при реальной
        отправке, а няня пробегает повторно — раньше затирала реальное время детектом (баг)."""
        now = utcnow_iso()
        # skip_reason=NULL: ручной отклик по вакансии, которую бот ранее срезал,
        # не должен тащить устаревшую метку среза в позитивный статус (иначе
        # 'sent' со skip_reason='нет HR-ключа' — ложный след в воронке).
        cur = self.conn.execute(
            "UPDATE hh_applications SET status='sent', skip_reason=NULL, "
            "sent_at = COALESCE(sent_at, ?), applied_by = COALESCE(applied_by, ?) "
            "WHERE vacancy_id=?",
            (now, source, vac_id))
        if cur.rowcount:
            self.conn.commit()
            return "hh"
        try:
            cur = self.conn.execute(
                "UPDATE tg_vacancies SET outreach_status='sent', outreach_sent_at=COALESCE(outreach_sent_at,?), outreach_by=COALESCE(outreach_by,?) WHERE id=?",
                (now, source, int(vac_id)))
            if cur.rowcount:
                self.conn.commit()
                return "tg"
        except (ValueError, TypeError):
            pass
        return ""

    # ---------------- внутреннее ----------------
    # ---------------- Каталог каналов (channel_catalog) ----------------

    @_db_locked
    def reject_catalog_channels(
        self, select: Callable[[list[dict]], dict[str, str]], *,
        before: Callable[[], object] | None = None,
        set_kind: Callable[[str, str], str | None] | None = None,
    ) -> tuple[dict[str, str], int, object]:
        """Classify and reject eligible catalog rows in one write transaction."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            before_result = before() if before is not None else None
            rows = [dict(row) for row in self.conn.execute(
                f"SELECT {_CATALOG_SELECT_LIGHT} FROM channel_catalog")]
            marks = select(rows)
            now = utcnow_iso()
            count = 0
            for username, reason in marks.items():
                cursor = self.conn.execute(
                    "UPDATE channel_catalog SET status='rejected', reject_reason=?, updated_at=?, "
                    "kind=COALESCE(kind, ?) WHERE username=? AND status='candidate'",
                    (reason, now, set_kind(username, reason) if set_kind else None, username))
                count += cursor.rowcount
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise
        return marks, count, before_result

    @_db_locked
    def set_catalog_labels(self, labels: list[dict]) -> int:
        """Update candidate labels atomically without changing catalog metadata."""
        count = 0
        try:
            now = utcnow_iso()
            for label in labels:
                if label['kind'] is None:
                    cursor = self.conn.execute(
                        "UPDATE channel_catalog SET liveness=CASE WHEN ?='no_data' "
                        "THEN COALESCE(liveness, 'no_data') ELSE ? END, labeled_at=? "
                        "WHERE username=? AND status='candidate'",
                        (label['liveness'], label['liveness'], now, label['username']),
                    )
                else:
                    cursor = self.conn.execute(
                        "UPDATE channel_catalog SET kind=?, purpose=?, purpose_direction=?, "
                        "liveness=CASE WHEN ?='no_data' THEN COALESCE(liveness, 'no_data') "
                        "ELSE ? END, labeled_at=? WHERE username=? AND status='candidate'",
                        (label['kind'], label['purpose'], label['purpose_direction'],
                         label['liveness'], label['liveness'], now, label['username']),
                    )
                count += cursor.rowcount
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return count

    @_db_locked
    def upsert_catalog_channel(self, username: str, **fields: Any) -> bool:
        """Вставить/обновить запись каталога. True — если запись НОВАЯ.

        Идемпотентно: повторный прогон наполнения пересчитывает метрики, но не плодит
        дубли и не трогает поля, которые наполнение не считает (direction/status —
        их ставят другие шаги: разметка направлений и онбординг).
        """
        uname = (username or "").lstrip("@").strip().lower()
        if not uname:
            # username — PRIMARY KEY; пустая строка создала бы «канал без имени»,
            # который попадёт в выборки и статистику, но подписаться по нему нельзя.
            raise ValueError("upsert_catalog_channel: пустой username")
        now = utcnow_iso()
        self.conn.execute("SAVEPOINT catalog_upsert")
        try:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO channel_catalog(username, first_seen, updated_at) "
                "VALUES (?,?,?)", (uname, now, now))
            is_new = cur.rowcount > 0
            cols = [c for c in fields if c in _CATALOG_UPDATABLE]
            if cols:
                set_clause = ", ".join(f"{c}=?" for c in cols)
                values = [fields[c] for c in cols]
                values.append(now)
                values.append(uname)
                self.conn.execute(
                    f"UPDATE channel_catalog SET {set_clause}, updated_at=? WHERE username=?",
                    values)
        except Exception:
            self.conn.execute("ROLLBACK TO SAVEPOINT catalog_upsert")
            self.conn.execute("RELEASE SAVEPOINT catalog_upsert")
            raise
        self.conn.execute("RELEASE SAVEPOINT catalog_upsert")
        self.conn.commit()
        return is_new

    @_db_locked
    def get_catalog(self, tier: str | None = None, direction: str | None = None,
                    status: str | None = None, limit: int = 500,
                    exclude_chats: bool = False, known_type_only: bool = False, *,
                    exclude_rejected: bool = False) -> list:
        """Выборка из каталога, отсортированная по качеству (лучшие первыми).

        `exclude_chats` убирает группы (`peer_type='chat'`): в чате постит кто угодно,
        для мониторинга это шум и дубли. Фильтром, а не штрафом в скоринге, НАМЕРЕННО —
        чат объявлений объективно богат вакансиями, вопрос лишь в том, нужен ли он
        конкретному профилю. Решение принимает выборка, а не оценка канала.

        ВАЖНО про неизвестный тип: `peer_type IS NULL` значит «мы не знаем», а не
        «это канал» — метаданные есть только у записей из TGStat-пулов, у пришедших
        из discovery их нет. Сам по себе `exclude_chats` такие записи ОСТАВЛЯЕТ (иначе
        потеряли бы ~1930 кандидатов, среди которых целевые), поэтому среди них могут
        оказаться непомеченные группы. `known_type_only=True` — строгий режим: только
        записи с подтверждённым типом; его и надо включать там, где нельзя трактовать
        отсутствие данных как вердикт (класс B из CLAUDE.md).
        """
        where, params = [], []
        if exclude_rejected:
            where.append("status <> 'rejected'")
        if exclude_chats:
            where.append("(peer_type IS NULL OR peer_type <> 'chat')")
        if known_type_only:
            where.append("peer_type IS NOT NULL")
        if tier:
            where.append("tier=?")
            params.append(tier)
        if direction:
            where.append("direction=?")
            params.append(direction)
        if status:
            where.append("status=?")
            params.append(status)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        params.append(limit)
        return self.conn.execute(
            f"SELECT {_CATALOG_SELECT_LIGHT} FROM channel_catalog{clause} "
            "ORDER BY quality_score DESC, job_posts DESC LIMIT ?", params).fetchall()

    @_db_locked
    def catalog_tier(self, username: str) -> str | None:
        """Вернуть tier одного канала каталога или None, если он отсутствует."""
        uname = (username or '').lstrip('@').strip().lower()
        row = self.conn.execute('SELECT tier FROM channel_catalog WHERE username=?', (uname,)).fetchone()
        return row['tier'] if row else None

    @_db_locked
    def catalog_stats(self) -> dict:
        """Сводка по каталогу: сколько в каком тире/статусе (для отчёта и /health)."""
        rows = self.conn.execute(
            "SELECT COALESCE(tier,'?') AS tier, COUNT(*) AS n "
            "FROM channel_catalog GROUP BY tier").fetchall()
        total = self.conn.execute("SELECT COUNT(*) AS n FROM channel_catalog").fetchone()["n"]
        labeled = self.conn.execute(
            "SELECT COUNT(*) AS n FROM channel_catalog WHERE direction IS NOT NULL").fetchone()["n"]
        return {"total": total, "labeled": labeled,
                "by_tier": {r["tier"]: r["n"] for r in rows}}

    @_db_locked
    def onboard_enqueue(self, rows) -> None:
        now = utcnow_iso()
        self.conn.executemany(
            "INSERT OR IGNORE INTO channel_onboard"
            "(username, mode, status, quality_score, queued_at) VALUES (?, ?, 'queued', ?, ?)",
            [(name.strip().lstrip('@').lower(), mode, score, now) for name, mode, score in rows])
        self.conn.commit()

    @_db_locked
    def onboard_next_queued(self, skip_push=False, cached_only=False, batch_only=False):
        """`batch_only` — без истёкших заявок (pull + `requested_at`, #164 Р1): они
        обрабатываются, но не держат пакет онбординга и не дают «завершён»."""
        return self.conn.execute(
            f"SELECT *, {EXPIRED_REQUEST_SQL} AS expired_request FROM channel_onboard "
            "WHERE status IN ('queued', 'joining') "
            f"AND (?=0 OR NOT {EXPIRED_REQUEST_SQL}) "
            "AND (?=0 OR mode='pull') "
            "AND (?=0 OR (mode='pull' AND peer_id IS NOT NULL AND access_hash IS NOT NULL)) "
            "ORDER BY CASE WHEN status='joining' THEN 0 ELSE 1 END, "
            "attempts ASC, CASE WHEN mode='push' THEN 0 ELSE 1 END, "
            "quality_score DESC, queued_at, username LIMIT 1",
            (int(batch_only), int(skip_push), int(cached_only))
        ).fetchone()

    @_db_locked
    def post_search_action_count_since(self, action, since):
        return self.conn.execute(
            "SELECT COUNT(*) FROM action_log WHERE module='tg_post_search' AND action=? AND ts>=?",
            (action, since)).fetchone()[0]

    @_db_locked
    def hashtag_action_count_since(self, action, since):
        return self.conn.execute(
            "SELECT COUNT(*) FROM action_log WHERE module='tg_hashtag' AND action=? AND ts>=?",
            (action, since)).fetchone()[0]

    @_db_locked
    def hashtag_action_count_by_direction_since(self, action, since, target_direction='hr'):
        counts = {}
        for row in self.conn.execute(
                "SELECT detail FROM action_log WHERE module='tg_hashtag' AND action=? AND ts>=?",
                (action, since)):
            match = re.search(r'(?:^|\s)dir=([a-z_]+)(?:\s|$)', row[0] or '')
            direction = match.group(1) if match else target_direction
            if direction is not None:
                counts[direction] = counts.get(direction, 0) + 1
        return counts

    @_db_locked
    def catalog_direction_counts(self, since=None, source=None):
        where, params = [], []
        if since is not None:
            where.append('first_seen>=?')
            params.append(since)
        if source is not None:
            where.append('source=?')
            params.append(source)
        clause = ' WHERE ' + ' AND '.join(where) if where else ''
        return {row[0]: row[1] for row in self.conn.execute(
            'SELECT direction, COUNT(*) FROM channel_catalog' + clause + ' GROUP BY direction', params)}

    @_db_locked
    def catalog_labeled_count(self) -> int:
        """Сколько строк каталога (кроме rejected) размечено: `purpose` заполнен.
        0 — каталог без меток, онборду выбирать не из чего (подсказка в /channels)."""
        return self.conn.execute(
            "SELECT COUNT(*) FROM channel_catalog WHERE status <> 'rejected' "
            "AND purpose IS NOT NULL").fetchone()[0]

    @_db_locked
    def catalog_names(self):
        return [row[0] for row in self.conn.execute('SELECT username FROM channel_catalog')]

    @_db_locked
    def import_catalog_rows(self, rows: list[dict], *, fill: Iterable[dict] = (),
                            source: str = "import") -> tuple[int, int, int]:
        """Insert new rows (existing ones untouched) and, for `fill` rows, set
        `catalog_transfer.FILL_COLUMNS` only where the local value is NULL.
        Returns (added, ignored, filled); one SAVEPOINT — a failure writes nothing."""
        self.conn.execute("SAVEPOINT catalog_import")
        try:
            added, filled = self._import_catalog_rows(rows, fill, source)
            self.conn.execute("RELEASE SAVEPOINT catalog_import")
        except Exception:
            self.conn.execute("ROLLBACK TO SAVEPOINT catalog_import")
            self.conn.execute("RELEASE SAVEPOINT catalog_import")
            raise
        self.conn.commit()
        return added, len(rows) - added, filled

    def _import_catalog_rows(self, rows, fill, source):
        from core.catalog_transfer import EXPORT_COLUMNS, FILL_COLUMNS

        added = filled = 0
        for row in rows:
            columns = [column for column in EXPORT_COLUMNS if column in row]
            names = [*columns, "source", "first_seen", "updated_at"]
            now = utcnow_iso()
            values = [*(row[column] for column in columns), source, now, now]
            cursor = self.conn.execute(
                f"INSERT OR IGNORE INTO channel_catalog ({', '.join(names)}) "
                f"VALUES ({', '.join('?' for _ in names)})", values)
            added += cursor.rowcount
        for row in fill:
            columns = [column for column in FILL_COLUMNS if row.get(column) is not None]
            if not columns:
                continue
            cursor = self.conn.execute(
                "UPDATE channel_catalog SET "
                + ", ".join(f"{column}=COALESCE({column}, ?)" for column in columns)
                + ", updated_at=? WHERE username=? AND ("
                + " OR ".join(f"{column} IS NULL" for column in columns) + ")",
                [*(row[column] for column in columns), utcnow_iso(), row["username"]])
            filled += cursor.rowcount
        return added, filled

    @_db_locked
    def import_catalog_with_marker(self, raw_rows, *, marker_key: str, marker: dict):
        """Plan and import catalog rows and their marker atomically."""
        from core.catalog_transfer import plan_import

        self.conn.execute("SAVEPOINT catalog_autoload")
        try:
            plan = plan_import(raw_rows, self.catalog_names())
            added, filled = self._import_catalog_rows(plan.to_add, plan.to_fill, "import")
            self._write_meta(marker_key, json.dumps({**marker, "added": added, "filled": filled}))
            self.conn.execute("RELEASE SAVEPOINT catalog_autoload")
        except Exception:
            self.conn.execute("ROLLBACK TO SAVEPOINT catalog_autoload")
            self.conn.execute("RELEASE SAVEPOINT catalog_autoload")
            raise
        self.conn.commit()
        return plan, added, filled

    @_db_locked
    def set_catalog_samples(self, samples: dict[str, list[str]]) -> int:
        """Store post samples (JSON array, ensure_ascii=False) on existing catalog rows
        atomically; returns the number of updated rows."""
        count = 0
        try:
            for username, texts in samples.items():
                cursor = self.conn.execute(
                    "UPDATE channel_catalog SET sample_posts=? WHERE username=?",
                    (json.dumps(list(texts), ensure_ascii=False),
                     (username or "").strip().lstrip("@").lower()))
                count += cursor.rowcount
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return count

    @_db_locked
    def insert_hashtag_catalog_channel(self, username, **fields):
        name = username.strip().lstrip('@').lower()
        columns = [column for column in fields if column in _CATALOG_UPDATABLE]
        now = utcnow_iso()
        names = ['username', 'first_seen', 'updated_at', *columns]
        values = [name, now, now, *(fields[column] for column in columns)]
        cursor = self.conn.execute(
            f"INSERT OR IGNORE INTO channel_catalog ({', '.join(names)}) "
            f"VALUES ({', '.join('?' for _ in names)})", values)
        self.conn.commit()
        return bool(cursor.rowcount)

    @_db_locked
    def existing_catalog_row(self, username):
        return self.conn.execute('SELECT * FROM channel_catalog WHERE username=?',
                                 (username.strip().lstrip('@').lower(),)).fetchone()

    @_db_locked
    def label_existing_catalog(self, username, *, channel_id, title, posts_seen,
                               job_posts, job_rate, spam_share, last_post_ts, liveness, direction=None):
        now = utcnow_iso()
        self.conn.execute(
            "UPDATE channel_catalog SET channel_id=?, title=?, posts_seen=?, job_posts=?, "
            "job_rate=?, spam_share=?, last_post_ts=?, kind='channel', purpose='vacancies', "
            "purpose_direction=?, liveness=?, labeled_at=?, updated_at=? "
            "WHERE username=? AND purpose IS NULL AND status<>'rejected'",
            (str(channel_id), title, posts_seen, job_posts, job_rate, spam_share, last_post_ts,
             direction, liveness, now, now, username))
        self.conn.commit()

    @_db_locked
    def onboard_insert_existing(self, username, peer_id, access_hash, quality_score=None):
        now = utcnow_iso()
        cursor = self.conn.execute(
            "INSERT OR IGNORE INTO channel_onboard "
            "(username, mode, status, was_member, settings_ok, peer_id, access_hash, "
            "quality_score, queued_at, done_at, starter_set) VALUES (?, 'push', 'active', 1, 0, ?, ?, ?, ?, ?, ?)",
            (username.strip().lstrip('@').lower(), peer_id, access_hash, quality_score, now, now,
             EXISTING_SUBS_SET))
        self.conn.commit()
        return bool(cursor.rowcount)

    @_db_locked
    def onboard_enqueue_with_peer(self, rows):
        count = 0
        for name, score, peer_id, access_hash in rows:
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO channel_onboard "
                "(username, mode, status, quality_score, queued_at, peer_id, access_hash) "
                "VALUES (?, 'pull', 'queued', ?, ?, ?, ?)",
                (name.strip().lstrip('@').lower(), score, utcnow_iso(), peer_id, access_hash))
            count += cursor.rowcount
        self.conn.commit()
        return count

    @_db_locked
    def last_relevant_vacancies(self):
        return {row[0]: row[1] for row in self.conn.execute(
            "SELECT source_channel, MAX(created_at) FROM tg_vacancies "
            "WHERE is_test=0 AND (relevance='relevant' OR status='digested') GROUP BY source_channel")}

    @_db_locked
    def onboard_attempts_since(self, since):
        return self.conn.execute(
            "SELECT COUNT(*) FROM action_log WHERE module='tg_onboard' "
            "AND action='activation_attempt' AND ts >= ?", (since,)).fetchone()[0]

    @_db_locked
    def onboard_requested_due(self, before):
        return self.conn.execute(
            "SELECT * FROM channel_onboard WHERE status='requested' "
            "AND (last_attempt_at IS NULL OR last_attempt_at <= ?) "
            "ORDER BY last_attempt_at, queued_at, username LIMIT 1", (before,)).fetchone()

    @_db_locked
    def onboard_mark(self, username, **fields) -> None:
        allowed = {'mode', 'status', 'was_member', 'attempts', 'last_error', 'peer_id',
                   'access_hash', 'last_msg_id', 'quality_score', 'queued_at', 'done_at', 'left_at',
                   'settings_ok', 'last_attempt_at', 'missing_in_dialogs', 'missing_observed_at',
                   'join_state', 'join_attempts', 'read_failures', 'requested_at', 'bot_joined'}
        self._update('channel_onboard', allowed, username.strip().lstrip('@').lower(),
                     fields, 'username')

    @_db_locked
    def onboard_list(self, status=None, mode=None):
        clauses, values = [], []
        for column, value in (('status', status), ('mode', mode)):
            if value is not None:
                clauses.append(column + '=?')
                values.append(value)
        where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
        return self.conn.execute(
            'SELECT * FROM channel_onboard' + where + ' ORDER BY quality_score DESC, username',
            values).fetchall()

    @_db_locked
    def onboard_counts(self):
        rows = self.conn.execute(
            'SELECT mode, status, COUNT(*) AS n FROM channel_onboard GROUP BY mode, status'
        ).fetchall()
        return {(row['mode'], row['status']): row['n'] for row in rows}

    @_db_locked
    def onboard_done_since(self, iso):
        return self.conn.execute(
            'SELECT COUNT(*) FROM channel_onboard WHERE done_at >= ? AND '
            '(starter_set IS NULL OR starter_set <> ?) AND '
            f'NOT {EXPIRED_REQUEST_SQL}',
            (iso, EXISTING_SUBS_SET)).fetchone()[0]

    @_db_locked
    def onboard_pull_active(self):
        """Rows the pull loop reads: active pull rows, active push rows that joined from
        pull and still need one catch-up read (`join_state='final_read'`), and pull starter
        rows whose join request waits for approval (`requested` + `join_state='wanted'`:
        read without subscription meanwhile, #150 К6)."""
        return self.conn.execute(
            "SELECT * FROM channel_onboard WHERE "
            "(status='active' AND (mode='pull' OR (mode='push' AND join_state='final_read'))) "
            "OR (status='requested' AND mode='pull' AND join_state='wanted') "
            "ORDER BY quality_score DESC, username").fetchall()

    @_db_locked
    def onboard_enqueue_starter(self, rows, *, meta_key, expected_meta, meta_value):
        """Starter channels (#150 К6): insert as pull + `join_state='wanted'` and write the
        starter meta in one transaction, compare-and-set on the meta: if it is no longer
        `expected_meta` (another starter run won the race), nothing is written and None
        is returned so the caller recomputes. Otherwise returns the inserted usernames
        (existing rows are left untouched). `meta_value` is a callable(inserted) -> str."""
        import uuid

        now = utcnow_iso()
        starter_set = uuid.uuid4().hex
        inserted = []
        self.conn.execute("SAVEPOINT onboard_starter")
        try:
            row = self.conn.execute("SELECT value FROM kv WHERE key=?", (meta_key,)).fetchone()
            if (row["value"] if row else None) != expected_meta:
                self.conn.execute("RELEASE SAVEPOINT onboard_starter")
                return None
            for name, score in rows:
                name = name.strip().lstrip('@').lower()
                cursor = self.conn.execute(
                    "INSERT OR IGNORE INTO channel_onboard (username, mode, status, quality_score, "
                    "queued_at, join_state, starter_set) VALUES (?, 'pull', 'queued', ?, ?, 'wanted', ?)",
                    (name, score, now, starter_set))
                if cursor.rowcount:
                    inserted.append(name)
            self._write_meta(meta_key, meta_value(inserted))
            self.conn.execute("RELEASE SAVEPOINT onboard_starter")
        except Exception:
            self.conn.execute("ROLLBACK TO SAVEPOINT onboard_starter")
            self.conn.execute("RELEASE SAVEPOINT onboard_starter")
            raise
        self.conn.commit()
        return inserted

    @_db_locked
    def onboard_next_join(self, read_wait_attempts):
        """Next pull row waiting for the background join (#150 К6): already read via a
        cached peer, so the join needs no username resolve. Joins of a starter set start
        only after every row of THAT set is on reading (1в, 14.11); a set = rows of one
        starter run (`starter_set` id), so a later profile's set does not hold back an
        earlier one. A row still waiting for its pull activation stops blocking after
        `read_wait_attempts` failures that were not FloodWait (`read_failures`, 1а)."""
        return self.conn.execute(
            "SELECT * FROM channel_onboard AS c WHERE c.status='active' AND c.mode='pull' "
            "AND c.join_state='wanted' AND c.peer_id IS NOT NULL AND c.access_hash IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM channel_onboard AS w WHERE w.join_state='wanted' "
            "AND w.status IN ('queued', 'joining') AND w.starter_set=c.starter_set "
            "AND COALESCE(w.read_failures, 0) < ?) "
            "ORDER BY c.join_attempts ASC, c.quality_score DESC, c.queued_at, c.username LIMIT 1",
            (read_wait_attempts,)).fetchone()

    @_db_locked
    def onboard_join_gave_up_since(self, since):
        """Starter channels the bot did not join since `since` (#150 К6: attempts ceiling —
        3а, permanent join error — Зб) as [(username, reason)], the latest reason per
        channel, sorted by username — for the batch completion notice."""
        latest = {}
        for target, detail in self.conn.execute(
                "SELECT target, detail FROM action_log WHERE module='tg_onboard' "
                "AND action='join_gave_up' AND ts >= ? ORDER BY ts, id", (since,)):
            latest[target] = detail
        return sorted(latest.items())

    @_db_locked
    def onboard_catalog_candidates(self, spam_cutoff, *, with_samples=True):
        """Catalog rows eligible for onboarding by labels (#153): vacancies, alive,
        channel/chat, not rejected, spam below cutoff. `tier` is not a filter.
        `with_samples=False` — те же строки без тяжёлой колонки `sample_posts`
        (перепроверка выбора без ранжирования)."""
        columns = "*" if with_samples else _CATALOG_SELECT_LIGHT
        return self.conn.execute(
            f"SELECT {columns} FROM channel_catalog WHERE status <> 'rejected' "
            "AND purpose='vacancies' AND liveness IN ('active_30d','active_90d') "
            "AND kind IN ('channel','chat') "
            "AND (spam_share IS NULL OR spam_share < ?) ORDER BY quality_score DESC, username",
            (spam_cutoff,)).fetchall()

    @_db_locked
    def _update(self, table: str, allowed: Iterable[str], key_val: Any,
                fields: dict[str, Any], key_col: str = "id") -> None:
        cols = [c for c in fields if c in set(allowed)]
        if not cols:
            return
        set_clause = ", ".join(f"{c}=?" for c in cols)
        values = [fields[c] for c in cols]
        values.append(key_val)
        self.conn.execute(
            f"UPDATE {table} SET {set_clause} WHERE {key_col}=?", values
        )
        self.conn.commit()


    # ---------------- Habr Career ----------------
    @_db_locked
    def habr_seen_ids(self, ids):
        if not ids:
            return set()
        result = set()
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            query = ','.join('?' for _ in batch)
            result.update(row[0] for row in self.conn.execute(
                f'SELECT habr_id FROM habr_vacancies WHERE habr_id IN ({query})', batch))
        return result

    @_db_locked
    def habr_insert(self, vac_fields, status):
        fields = ('habr_id', 'title', 'company', 'url', 'divisions', 'grade', 'salary',
                  'predicted_salary', 'skills', 'locations', 'remote', 'published_at', 'norm_key')
        now = utcnow_iso()
        values = [vac_fields.get(key) for key in fields] + [status, now, now]
        columns = ','.join(fields) + ',status,created_at,updated_at'
        cursor = self.conn.execute(f"INSERT OR IGNORE INTO habr_vacancies ({columns}) VALUES ({','.join('?' for _ in values)})", values)
        self.conn.commit()
        return cursor.rowcount == 1

    @_db_locked
    def habr_pending(self, limit):
        return self.conn.execute("SELECT * FROM habr_vacancies WHERE status='pending' ORDER BY llm_errors ASC, created_at, id LIMIT ?", (limit,)).fetchall()

    @_db_locked
    def habr_count(self, status):
        return self.conn.execute('SELECT COUNT(*) FROM habr_vacancies WHERE status=?', (status,)).fetchone()[0]

    @_db_locked
    def habr_undelivered(self, limit):
        return self.conn.execute("SELECT * FROM habr_vacancies WHERE status='matched' AND delivered_at IS NULL ORDER BY created_at,id LIMIT ?", (limit,)).fetchall()

    @_db_locked
    def habr_bump_attempt(self, habr_id, max_attempts):
        self.conn.execute("UPDATE habr_vacancies SET attempts=attempts+1, status=CASE WHEN attempts+1>=? THEN 'failed' ELSE 'pending' END, updated_at=? WHERE habr_id=? AND status='pending'", (max_attempts, utcnow_iso(), habr_id))
        row = self.conn.execute('SELECT status FROM habr_vacancies WHERE habr_id=?', (habr_id,)).fetchone()
        self.conn.commit()
        return row['status'] if row else None

    @_db_locked
    def habr_bump_llm_error(self, habr_id, max_llm_errors) -> str:
        self.conn.execute("UPDATE habr_vacancies SET llm_errors=llm_errors+1, status=CASE WHEN llm_errors+1>=? THEN 'error' ELSE 'pending' END, updated_at=? WHERE habr_id=? AND status='pending'", (max_llm_errors, utcnow_iso(), habr_id))
        row = self.conn.execute('SELECT status FROM habr_vacancies WHERE habr_id=?', (habr_id,)).fetchone()
        self.conn.commit()
        return row['status'] if row else None

    @_db_locked
    def habr_save_score(self, habr_id, status, match_scores_json, best_key, best_score, analysis_info=None):
        self.conn.execute("UPDATE habr_vacancies SET status=?,match_scores=?,best_key=?,best_score=?,analysis_info=?,updated_at=? WHERE habr_id=? AND status='pending'", (status, match_scores_json, best_key, best_score, analysis_info, utcnow_iso(), habr_id))
        self.conn.commit()

    @_db_locked
    def habr_mark_delivered(self, habr_id):
        now = utcnow_iso()
        self.conn.execute("UPDATE habr_vacancies SET delivered_at=?,updated_at=? WHERE habr_id=? AND status='matched'", (now, now, habr_id))
        self.conn.commit()

    @_db_locked
    def habr_set_status(self, habr_id, from_statuses, to):
        if not from_statuses:
            return False
        placeholders = ','.join('?' for _ in from_statuses)
        cur = self.conn.execute(f'UPDATE habr_vacancies SET status=?,updated_at=? WHERE habr_id=? AND status IN ({placeholders})', (to, utcnow_iso(), habr_id, *from_statuses))
        self.conn.commit()
        return cur.rowcount == 1

    @_db_locked
    def habr_get(self, habr_id):
        return self.conn.execute('SELECT * FROM habr_vacancies WHERE habr_id=?', (habr_id,)).fetchone()

    @_db_locked
    def habr_deferred(self):
        return self.conn.execute(
            "SELECT * FROM habr_vacancies WHERE status='deferred' ORDER BY created_at DESC"
        ).fetchall()

    # ---------------- Open boards (part_ats) ----------------
    @_db_locked
    def ats_seen_ids(self, source, ext_ids):
        result = set()
        for start in range(0, len(ext_ids), 500):
            batch = ext_ids[start:start + 500]
            placeholders = ','.join('?' for _ in batch)
            result.update(row[0] for row in self.conn.execute(
                f'SELECT ext_id FROM board_vacancies WHERE source=? AND ext_id IN ({placeholders})',
                (source, *batch)))
        return result

    @_db_locked
    def ats_insert(self, fields, status):
        names = ('source', 'ext_id', 'title', 'company', 'locations', 'url', 'posted_at', 'salary',
                 'description', 'norm_key', 'geo_unknown', 'reason')
        now = utcnow_iso()
        values = [fields.get(key, 0 if key == 'geo_unknown' else None) for key in names] + [status, now, now]
        columns = ','.join(names) + ',status,created_at,updated_at'
        cursor = self.conn.execute(f"INSERT OR IGNORE INTO board_vacancies ({columns}) VALUES ({','.join('?' for _ in values)})", values)
        self.conn.commit()
        return cursor.rowcount == 1

    @_db_locked
    def ats_pending(self, limit):
        return self.conn.execute("SELECT * FROM board_vacancies WHERE status='pending' ORDER BY llm_errors,id LIMIT ?", (limit,)).fetchall()

    @_db_locked
    def ats_undelivered(self, limit):
        return self.conn.execute("SELECT * FROM board_vacancies WHERE status='matched' AND delivered_at IS NULL ORDER BY id LIMIT ?", (limit,)).fetchall()

    @_db_locked
    def ats_count(self, status):
        return self.conn.execute('SELECT COUNT(*) FROM board_vacancies WHERE status=?', (status,)).fetchone()[0]

    @_db_locked
    def ats_bump_attempt(self, ident, max_attempts):
        self.conn.execute("UPDATE board_vacancies SET attempts=attempts+1,status=CASE WHEN attempts+1>=? THEN 'failed' ELSE 'pending' END,updated_at=? WHERE id=? AND status='pending'", (max_attempts, utcnow_iso(), ident))
        row = self.conn.execute('SELECT status FROM board_vacancies WHERE id=?', (ident,)).fetchone()
        self.conn.commit()
        return row['status'] if row else None

    @_db_locked
    def ats_bump_llm_error(self, ident, max_llm_errors):
        self.conn.execute("UPDATE board_vacancies SET llm_errors=llm_errors+1,status=CASE WHEN llm_errors+1>=? THEN 'error' ELSE 'pending' END,updated_at=? WHERE id=? AND status='pending'", (max_llm_errors, utcnow_iso(), ident))
        row = self.conn.execute('SELECT status FROM board_vacancies WHERE id=?', (ident,)).fetchone()
        self.conn.commit()
        return row['status'] if row else None

    @_db_locked
    def ats_save_score(self, ident, status, match_scores_json, best_key, best_score, analysis_info=None, reason=None):
        self.conn.execute("UPDATE board_vacancies SET status=?,match_scores=?,best_key=?,best_score=?,analysis_info=?,reason=COALESCE(?,reason),updated_at=? WHERE id=? AND status='pending'", (status, match_scores_json, best_key, best_score, analysis_info, reason, utcnow_iso(), ident))
        self.conn.commit()

    @_db_locked
    def ats_mark_delivered(self, ident):
        now = utcnow_iso()
        self.conn.execute("UPDATE board_vacancies SET delivered_at=?,updated_at=? WHERE id=? AND status='matched'", (now, now, ident))
        self.conn.commit()

    @_db_locked
    def ats_set_status(self, ident, from_statuses, to, *, reason=None):
        if not from_statuses:
            return False
        placeholders = ','.join('?' for _ in from_statuses)
        cur = self.conn.execute(f'UPDATE board_vacancies SET status=?,updated_at=?,reason=COALESCE(?,reason) WHERE id=? AND status IN ({placeholders})', (to, utcnow_iso(), reason, ident, *from_statuses))
        self.conn.commit()
        return cur.rowcount == 1

    @_db_locked
    def ats_get(self, ident):
        return self.conn.execute('SELECT * FROM board_vacancies WHERE id=?', (ident,)).fetchone()

    @_db_locked
    def ats_deferred(self):
        return self.conn.execute("SELECT * FROM board_vacancies WHERE status='deferred' ORDER BY created_at DESC").fetchall()

    @_db_locked
    def ats_delivered_peers(self, norm_key, exclude_id, since_iso):
        if not norm_key:
            return []
        return self.conn.execute('SELECT * FROM board_vacancies WHERE norm_key=? AND id<>? AND delivered_at>=?', (norm_key, exclude_id, since_iso)).fetchall()

    # ---------------- LinkedIn ----------------
    @_db_locked
    def linkedin_seen_ids(self, ids):
        if not ids:
            return set()
        result = set()
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            query = ','.join('?' for _ in batch)
            result.update(row[0] for row in self.conn.execute(
                f'SELECT linkedin_id FROM linkedin_vacancies WHERE linkedin_id IN ({query})', batch))
        return result

    @_db_locked
    def linkedin_insert(self, vac_fields, status):
        fields = ('linkedin_id', 'title', 'company', 'company_slug', 'location', 'url', 'posted_at', 'salary', 'norm_key', 'search_origin')
        now = utcnow_iso()
        values = [vac_fields.get(key) for key in fields] + [status, now, now]
        columns = ','.join(fields) + ',status,created_at,updated_at'
        cursor = self.conn.execute(f"INSERT OR IGNORE INTO linkedin_vacancies ({columns}) VALUES ({','.join('?' for _ in values)})", values)
        self.conn.commit()
        return cursor.rowcount == 1

    @_db_locked
    def linkedin_country_origin(self, linkedin_id):
        self.linkedin_country_origin_many([linkedin_id])

    @_db_locked
    def linkedin_country_origin_many(self, linkedin_ids):
        ids = list(linkedin_ids)
        if not ids:
            return
        placeholders = ','.join('?' for _ in ids)
        self.conn.execute(f"UPDATE linkedin_vacancies SET search_origin='country',status='pending' WHERE linkedin_id IN ({placeholders}) AND (status='pending' OR (status='filtered' AND search_origin='scope_cut'))", ids)
        self.conn.commit()

    @_db_locked
    def linkedin_pending(self, limit):
        return self.conn.execute("SELECT * FROM linkedin_vacancies WHERE status='pending' ORDER BY llm_errors ASC, created_at DESC, id DESC LIMIT ?", (limit,)).fetchall()

    @_db_locked
    def linkedin_pending_ages(self):
        return self.conn.execute("SELECT linkedin_id, posted_at, created_at FROM linkedin_vacancies WHERE status='pending'").fetchall()

    @_db_locked
    def linkedin_count(self, status):
        return self.conn.execute('SELECT COUNT(*) FROM linkedin_vacancies WHERE status=?', (status,)).fetchone()[0]

    @_db_locked
    def linkedin_undelivered(self, limit):
        return self.conn.execute("SELECT * FROM linkedin_vacancies WHERE status='matched' AND delivered_at IS NULL ORDER BY created_at,id LIMIT ?", (limit,)).fetchall()

    @_db_locked
    def linkedin_save_detail(self, linkedin_id, salary, desc_sig):
        """Зарплата со страницы вакансии + подпись описания (начало текста) для правила повтора (B97)."""
        self.conn.execute(
            "UPDATE linkedin_vacancies SET detail_salary=?, desc_sig=? WHERE linkedin_id=? AND status='pending'",
            (salary, desc_sig or None, linkedin_id),
        )
        self.conn.commit()

    @_db_locked
    def linkedin_delivered_peers(self, norm_key, exclude_id):
        """Уже доставленные записи с той же парой компания+позиция (кандидаты на повтор, B97)."""
        if not norm_key:
            return []
        return self.conn.execute(
            "SELECT * FROM linkedin_vacancies WHERE norm_key=? AND linkedin_id<>? AND delivered_at IS NOT NULL",
            (norm_key, exclude_id),
        ).fetchall()

    @_db_locked
    def linkedin_bump_attempt(self, linkedin_id, max_attempts):
        self.conn.execute("UPDATE linkedin_vacancies SET attempts=attempts+1, status=CASE WHEN attempts+1>=? THEN 'failed' ELSE 'pending' END, updated_at=? WHERE linkedin_id=? AND status='pending'", (max_attempts, utcnow_iso(), linkedin_id))
        row = self.conn.execute('SELECT status FROM linkedin_vacancies WHERE linkedin_id=?', (linkedin_id,)).fetchone()
        self.conn.commit()
        return row['status'] if row else None

    @_db_locked
    def linkedin_bump_llm_error(self, linkedin_id, max_llm_errors) -> str:
        self.conn.execute("UPDATE linkedin_vacancies SET llm_errors=llm_errors+1, status=CASE WHEN llm_errors+1>=? THEN 'error' ELSE 'pending' END, updated_at=? WHERE linkedin_id=? AND status='pending'", (max_llm_errors, utcnow_iso(), linkedin_id))
        row = self.conn.execute('SELECT status FROM linkedin_vacancies WHERE linkedin_id=?', (linkedin_id,)).fetchone()
        self.conn.commit()
        return row['status'] if row else None

    @_db_locked
    def linkedin_save_score(self, linkedin_id, status, match_scores_json, best_key, best_score, analysis_info=None, work_format=None, search_origin=None):
        self.conn.execute("UPDATE linkedin_vacancies SET status=?,match_scores=?,best_key=?,best_score=?,analysis_info=?,work_format=?,updated_at=?,search_origin=COALESCE(?,search_origin) WHERE linkedin_id=? AND status='pending'", (status, match_scores_json, best_key, best_score, analysis_info, work_format, utcnow_iso(), search_origin, linkedin_id))
        self.conn.commit()

    @_db_locked
    def linkedin_mark_delivered(self, linkedin_id):
        now = utcnow_iso()
        self.conn.execute("UPDATE linkedin_vacancies SET delivered_at=?,updated_at=? WHERE linkedin_id=? AND status='matched'", (now, now, linkedin_id))
        self.conn.commit()

    @_db_locked
    def linkedin_mark_stale(self, ids) -> int:
        ids = list(ids)
        now = utcnow_iso()
        count = 0
        try:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                placeholders = ','.join('?' for _ in chunk)
                cur = self.conn.execute(
                    f"UPDATE linkedin_vacancies SET status='stale', updated_at=? WHERE status='pending' AND linkedin_id IN ({placeholders})",
                    (now, *chunk),
                )
                count += cur.rowcount
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return count

    @_db_locked
    def linkedin_set_status(self, linkedin_id, from_statuses, to):
        if not from_statuses:
            return False
        placeholders = ','.join('?' for _ in from_statuses)
        cur = self.conn.execute(f'UPDATE linkedin_vacancies SET status=?,updated_at=? WHERE linkedin_id=? AND status IN ({placeholders})', (to, utcnow_iso(), linkedin_id, *from_statuses))
        self.conn.commit()
        return cur.rowcount == 1

    @_db_locked
    def linkedin_get(self, linkedin_id):
        return self.conn.execute('SELECT * FROM linkedin_vacancies WHERE linkedin_id=?', (linkedin_id,)).fetchone()

    @_db_locked
    def linkedin_deferred(self):
        return self.conn.execute(
            "SELECT * FROM linkedin_vacancies WHERE status='deferred' ORDER BY created_at DESC"
        ).fetchall()

    @_db_locked
    def habr_status_by_key(self, key):
        if not key:
            return None
        row = self.conn.execute('SELECT status FROM habr_vacancies WHERE norm_key=? ORDER BY id DESC LIMIT 1', (key,)).fetchone()
        return row['status'] if row else None
    @_db_locked
    def hh_status_by_key(self, key):
        from core.vacancy_key import norm_key
        if not key:
            return None
        for row in self.conn.execute('SELECT title,company,status FROM hh_applications ORDER BY id DESC'):
            if norm_key(row['company'], row['title']) == key:
                return row['status']
        return None


if __name__ == "__main__":
    # Быстрая проверка: python -m core.db
    from core.config import DB_PATH

    db = DB(DB_PATH)
    db.log("core", "selftest", result="ok", detail="db initialized")
    print(f"БД создана/открыта: {DB_PATH}")
    tables = db.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    print("Таблицы:", ", ".join(t["name"] for t in tables))
    db.close()

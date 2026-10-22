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
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS tg_vacancies (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        source_channel    TEXT NOT NULL,
        message_id        INTEGER NOT NULL,
        text              TEXT,
        content_hash      TEXT,                 -- хэш нормализованного текста (дедуп репостов)
        matched_keywords  TEXT,
        relevance         TEXT,                 -- relevant / rejected / maybe
        recruiter_contact TEXT,
        apply_method      TEXT,                 -- telegram/email/hh/linkedin/site/none
        apply_url         TEXT,                 -- ссылка/почта для отклика (если не telegram)
        status            TEXT NOT NULL DEFAULT 'new',  -- new / digested / processed
        outreach_text     TEXT,
        outreach_status   TEXT,                 -- pending / sent / skipped / no_contact
        outreach_sent_at  TEXT,
        created_at        TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_tg_vac ON tg_vacancies(source_channel, message_id)",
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
]

# Колонки, которые разрешено обновлять через update_* (защита от инъекций в SET).
_HH_UPDATABLE = {"title", "company", "url", "cover_letter", "status", "skip_reason", "sent_at"}
_TG_UPDATABLE = {
    "text", "matched_keywords", "relevance", "recruiter_contact",
    "apply_method", "apply_url", "status",
    "outreach_text", "outreach_status", "outreach_sent_at",
}

# Колонки, добавленные позже базовой схемы — доустанавливаем в существующих БД.
_MIGRATIONS = {
    "tg_vacancies": {"apply_method": "TEXT", "apply_url": "TEXT",
                     "content_hash": "TEXT"},
}
_LI_UPDATABLE = {"text", "status", "skip_reason", "sent_at"}
_DC_UPDATABLE = {"title", "subscribers", "source", "status", "screened_posts",
                 "relevant_posts", "relevance_rate", "seen_in", "screened_at"}


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def cache_key(*parts: str) -> str:
    """Стабильный ключ кэша из произвольных строк."""
    joined = "\x1f".join(parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


_URL_RE = re.compile(r"https?://\S+")
_NONWORD_RE = re.compile(r"[^0-9a-zа-яё]+")


def content_hash(text: str) -> str:
    """Хэш нормализованного текста поста — для дедупа кросс-канальных репостов.
    Нормализация: lower, убрать ссылки (часто с трекингом канала), оставить только
    буквы/цифры (эмодзи, пунктуация, пробелы игнорируются). Пустой текст -> ''."""
    t = (text or "").lower().replace("ё", "е")
    t = _URL_RE.sub("", t)
    t = _NONWORD_RE.sub("", t)
    if not t:
        return ""
    return hashlib.sha256(t.encode("utf-8")).hexdigest()


class DB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.init()

    def init(self) -> None:
        for stmt in SCHEMA:
            self.conn.execute(stmt)
        self._migrate()
        self.conn.commit()

    def _migrate(self) -> None:
        """Идемпотентно доустанавливает недостающие колонки (SQLite не умеет
        ADD COLUMN IF NOT EXISTS)."""
        for table, cols in _MIGRATIONS.items():
            existing = {r["name"] for r in
                        self.conn.execute(f"PRAGMA table_info({table})").fetchall()}
            for col, coltype in cols.items():
                if col not in existing:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {coltype}")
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

    def close(self) -> None:
        self.conn.close()

    # ---------------- журнал ----------------
    def log(self, module: str, action: str, target: str | None = None,
            result: str | None = None, detail: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO action_log(ts, module, action, target, result, detail) "
            "VALUES (?,?,?,?,?,?)",
            (utcnow_iso(), module, action, target, result, detail),
        )
        self.conn.commit()

    # ---------------- кэш LLM ----------------
    def cache_get(self, key: str) -> str | None:
        row = self.conn.execute(
            "SELECT response FROM llm_cache WHERE key=?", (key,)
        ).fetchone()
        return row["response"] if row else None

    def cache_set(self, key: str, kind: str, response: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO llm_cache(key, kind, response, created_at) "
            "VALUES (?,?,?,?)",
            (key, kind, response, utcnow_iso()),
        )
        self.conn.commit()

    # ---------------- Часть 1/3: tg_vacancies ----------------
    def tg_seen(self, source_channel: str, message_id: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM tg_vacancies WHERE source_channel=? AND message_id=?",
            (source_channel, message_id),
        ).fetchone()
        return row is not None

    def add_tg_vacancy(self, source_channel: str, message_id: int, text: str,
                       matched_keywords: str = "", relevance: str = "maybe",
                       recruiter_contact: str | None = None,
                       apply_method: str | None = None,
                       apply_url: str | None = None,
                       status: str = "new") -> int:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO tg_vacancies"
            "(source_channel, message_id, text, content_hash, matched_keywords, relevance, "
            " recruiter_contact, apply_method, apply_url, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (source_channel, message_id, text, content_hash(text), matched_keywords,
             relevance, recruiter_contact, apply_method, apply_url, status, utcnow_iso()),
        )
        self.conn.commit()
        if cur.lastrowid:
            return cur.lastrowid
        row = self.conn.execute(
            "SELECT id FROM tg_vacancies WHERE source_channel=? AND message_id=?",
            (source_channel, message_id),
        ).fetchone()
        return row["id"]

    def tg_content_digested(self, content_hash_val: str) -> bool:
        """Был ли уже переслан в дайджест пост с таким же содержимым (из любого
        канала)? Для дедупа кросс-канальных репостов. Пустой хэш -> False."""
        if not content_hash_val:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM tg_vacancies WHERE content_hash=? AND status='digested' LIMIT 1",
            (content_hash_val,),
        ).fetchone()
        return row is not None

    def update_tg_vacancy(self, vac_id: int, **fields: Any) -> None:
        self._update("tg_vacancies", _TG_UPDATABLE, vac_id, fields)

    def tg_pending_outreach(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM tg_vacancies "
            "WHERE relevance='relevant' AND recruiter_contact IS NOT NULL "
            "AND (outreach_status IS NULL OR outreach_status='pending') "
            "ORDER BY created_at"
        ).fetchall()

    def tg_without_contact(self) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM tg_vacancies "
            "WHERE relevance='relevant' AND recruiter_contact IS NULL "
            "ORDER BY created_at DESC"
        ).fetchall()

    # ---------------- Часть 2: hh_applications ----------------
    def hh_get(self, vacancy_id: str):
        return self.conn.execute(
            "SELECT * FROM hh_applications WHERE vacancy_id=?", (vacancy_id,)
        ).fetchone()

    def hh_seen(self, vacancy_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM hh_applications WHERE vacancy_id=?", (vacancy_id,)
        ).fetchone()
        return row is not None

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

    def update_hh(self, vacancy_id: str, **fields: Any) -> None:
        self._update("hh_applications", _HH_UPDATABLE, vacancy_id, fields,
                     key_col="vacancy_id")

    def hh_sent_since(self, since_iso: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM hh_applications "
            "WHERE status='sent' AND sent_at >= ?", (since_iso,)
        ).fetchone()
        return row["c"]

    # ---------------- Часть 4: linkedin_actions ----------------
    def li_seen(self, kind: str, target_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM linkedin_actions WHERE kind=? AND target_id=?",
            (kind, target_id),
        ).fetchone()
        return row is not None

    def add_li(self, kind: str, target_id: str, text: str = "",
               status: str = "drafted") -> int:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO linkedin_actions"
            "(kind, target_id, text, status, created_at) VALUES (?,?,?,?,?)",
            (kind, target_id, text, status, utcnow_iso()),
        )
        self.conn.commit()
        return cur.lastrowid or 0

    def li_sent_since(self, kind: str, since_iso: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM linkedin_actions "
            "WHERE kind=? AND status='sent' AND sent_at >= ?", (kind, since_iso)
        ).fetchone()
        return row["c"]

    # ---------------- Discovery: discovered_channels ----------------
    def candidate_exists(self, username: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM discovered_channels WHERE username=?", (username.lower(),)
        ).fetchone()
        return row is not None

    def add_candidate(self, username: str, source: str, title: str | None = None,
                      subscribers: int | None = None, seen_in: str | None = None) -> bool:
        """Добавить кандидата. Возвращает True, если это новый (не дубль)."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO discovered_channels"
            "(username, title, subscribers, source, status, seen_in, first_seen) "
            "VALUES (?,?,?,?, 'candidate', ?, ?)",
            (username.lower(), title, subscribers, source, seen_in, utcnow_iso()),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def update_candidate(self, username: str, **fields: Any) -> None:
        self._update("discovered_channels", _DC_UPDATABLE, username.lower(), fields,
                     key_col="username")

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

    def count_candidates(self, status: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM discovered_channels WHERE status=?", (status,)
        ).fetchone()
        return row["c"]

    # ---------------- внутреннее ----------------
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

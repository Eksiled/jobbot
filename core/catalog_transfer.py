"""Pure validation and planning for catalog transfers."""
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

FORMAT_NAME = "jobbot.channel_catalog"
FORMAT_VERSION = 1
# Owner state and future columns are excluded unless explicitly listed here.
EXPORT_COLUMNS = (
    "username", "channel_id", "title", "subscribers", "peer_type", "category",
    "language", "country", "posts_seen", "job_posts", "job_rate", "spam_share",
    "avg_views", "posts_per_day", "first_post_ts", "last_post_ts", "direction",
    "domain", "direction_hits", "quality_score", "tier",
)
COLUMN_TYPES = {column: (str,) for column in EXPORT_COLUMNS}
for _column in ("subscribers", "posts_seen", "job_posts"):
    COLUMN_TYPES[_column] = (int,)
for _column in ("job_rate", "spam_share", "avg_views", "posts_per_day", "quality_score"):
    COLUMN_TYPES[_column] = (int, float)


class CatalogFormatError(ValueError):
    """Invalid catalog transfer envelope."""


def build_export(rows: Iterable[Mapping], *, exported_at: str) -> dict:
    clean = [{column: row.get(column) for column in EXPORT_COLUMNS} for row in rows]
    clean.sort(key=lambda row: row["username"] or "")
    return {"format": FORMAT_NAME, "version": FORMAT_VERSION, "exported_at": exported_at,
            "columns": list(EXPORT_COLUMNS), "rows": clean}


def parse_payload(payload: object) -> list[dict]:
    if not isinstance(payload, dict):
        raise CatalogFormatError("payload must be an object")
    if payload.get("format") != FORMAT_NAME:
        raise CatalogFormatError("unknown catalog format")
    version = payload.get("version")
    if type(version) is not int or version != FORMAT_VERSION:
        raise CatalogFormatError(f"unknown format version {version!r}, this bot supports {FORMAT_VERSION}")
    if not isinstance(payload.get("rows"), list):
        raise CatalogFormatError("rows must be a list")
    return payload["rows"]


def normalize_row(raw) -> tuple[dict | None, str | None]:
    if not isinstance(raw, dict):
        return None, "row must be an object"
    username = raw.get("username")
    if not isinstance(username, str):
        return None, "invalid username"
    username = username.strip().lstrip("@").lower()
    if not re.fullmatch(r"[a-z][a-z0-9_]{3,31}", username):
        return None, "invalid username"
    clean = {"username": username}
    for column in EXPORT_COLUMNS[1:]:
        value = raw.get(column)
        if value is None:
            continue
        if type(value) not in COLUMN_TYPES[column]:
            return None, f"invalid type for {column}"
        clean[column] = value
    return clean, None


@dataclass
class ImportPlan:
    to_add: list[dict]
    skipped_existing: list[str]
    rejected: list[tuple[int, str]]


def plan_import(raw_rows, existing_usernames: Iterable[str]) -> ImportPlan:
    existing = {name.strip().lstrip("@").lower() for name in existing_usernames}
    seen = set()
    plan = ImportPlan([], [], [])
    for index, raw in enumerate(raw_rows):
        row, reason = normalize_row(raw)
        if row is None:
            plan.rejected.append((index, reason))
            continue
        name = row["username"]
        if name in seen:
            plan.rejected.append((index, "duplicate in file"))
        elif name in existing:
            plan.skipped_existing.append(name)
        else:
            plan.to_add.append(row)
        seen.add(name)
    return plan

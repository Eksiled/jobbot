"""#262: CV профиля для письма-конструктора (I/O по краям). В `data/cv/<профиль>/` может лежать несколько файлов на разных языках:
письмо строится по CV языка письма (язык — по тексту файла, не по имени), и вложение в TG-аутрич — тот же файл (не оба)."""
from __future__ import annotations

import logging
import threading
from pathlib import Path

from core import letter_build as lb
from core.cv_read import read_cv
from core.cv_store import cv_path_allowed

CV_SUFFIXES = (".docx", ".pdf", ".txt", ".md")
_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple[int, int, str]] = {}      # путь → (mtime, размер, текст): одна последняя версия на файл


def _read_cached(path: Path) -> str | None:
    """Текст CV; кэш по (путь, mtime, размер). Нечитаемый файл — WARN и `None` (сбой ≠ «нет CV на языке»: остальные файлы работают)."""
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
        with _CACHE_LOCK:
            hit = _CACHE.get(str(path))
            if hit is None or hit[:2] != stamp:
                _CACHE[str(path)] = hit = (*stamp, read_cv(path))      # старая версия файла вытесняется: кэш не растёт при правках CV
            return hit[2]
    except (OSError, ValueError) as exc:
        logging.getLogger("jobbot").warning("[letter_cv] CV %s не прочитан: %s", path.name, type(exc).__name__)
        return None


def cv_files(root: Path, cv_path: str) -> list[Path]:
    """Файлы CV профиля: указанный `cv_path` первым, затем соседи по его папке `data/cv/<ключ>/`. Пути вне `data/cv` не берутся."""
    main = cv_path_allowed(root, cv_path) if cv_path else None
    if main is None:
        return []
    files = [main] if main.is_file() else []
    try:
        siblings = sorted(p for p in main.parent.iterdir() if p.is_file() and p.suffix.lower() in CV_SUFFIXES and p != main)
    except OSError:
        siblings = []
    return files + [p for p in siblings if cv_path_allowed(root, p.relative_to(Path(root).resolve()).as_posix()) is not None]


def load_cvs(root: Path, cv_path: str) -> list[tuple[Path, str]]:
    """[(файл, текст)] читаемых CV профиля (порядок `cv_files`)."""
    out = []
    for path in cv_files(root, cv_path):
        text = _read_cached(path)
        if text is not None:
            out.append((path, text))
    return out


def pick_cv(cvs: list[tuple[Path, str]], russian: bool) -> tuple[Path | None, str, bool]:
    """(файл, текст, weak): CV на языке письма; нет такого — первый CV и weak=True (проверка слабее, WARN выше по стеку); нет CV — (None, "", True)."""
    if not cvs:
        return None, "", True
    text = lb.cv_for_language([t for _, t in cvs], russian)
    if text is not None:
        return next(p for p, t in cvs if t == text), text, False
    return cvs[0][0], cvs[0][1], True


def cv_path_for_language(root: Path, cv_path: str, russian: bool) -> str:
    """Путь вложения (относительно корня) — CV языка письма; нет CV на этом языке — исходный `cv_path`."""
    path, _text, weak = pick_cv(load_cvs(root, cv_path), russian)
    if path is None or weak:
        return cv_path
    return path.resolve().relative_to(Path(root).resolve()).as_posix()


def cv_texts(root: Path, cv_path: str) -> list[str]:
    """Тексты всех читаемых CV профиля (для `TextGen.cover_letter_draft/outreach_draft`: язык письма выбирается по тексту)."""
    return [text for _path, text in load_cvs(root, cv_path)]

"""Safe local storage for uploaded CV files."""
import os
import re
import tempfile
import unicodedata
from pathlib import Path


def is_windows_reserved(name: str) -> bool:
    return bool(re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])", name.split(".")[0].rstrip(" ")))


def safe_cv_filename(raw_name: str | None, suffix: str) -> str:
    name = re.split(r"[/\\]", raw_name or "")[-1]
    name = "".join(c for c in name if unicodedata.category(c) not in {"Cc", "Cf"} and c not in '<>:"/\\|?*')
    leading_dots = name.lstrip(" ").startswith(".")
    name = name.strip(". ")
    # Replace any supplied extension with the validated one.
    stem = name.rsplit(".", 1)[0] if "." in name else name
    if leading_dots and stem.casefold() == suffix.lstrip(".").casefold() and "." not in name:
        stem = ""
    stem = stem.rstrip(". ")
    if not stem or stem in {".", ".."}:
        stem = "cv"
    if is_windows_reserved(stem):
        stem = "_" + stem
    stem = stem[:120 - len(suffix)].rstrip(". ") or "cv"
    return stem + suffix


def cv_target(root: Path, key: str, filename: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        raise ValueError("Invalid CV key")
    base = (Path(root) / "data" / "cv" / key).resolve()
    target = (base / filename).resolve()
    if target == base or not target.is_relative_to(base):
        raise ValueError("CV path escapes its directory")
    return target


def cv_rel_path(root: Path, path: Path) -> str:
    return path.resolve().relative_to(Path(root).resolve()).as_posix()


def write_cv_atomic(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as fh:
            tmp = Path(fh.name)
            fh.write(data)
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)

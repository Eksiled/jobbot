"""Safe local storage for uploaded CV files."""
import os
import re
import shutil
import tempfile
import unicodedata
from datetime import datetime
from pathlib import Path

DRAFT_CV_KEY = "_draft"


def cv_path_allowed(root: Path, rel: str) -> Path | None:
    """Resolve a CV path only if it remains under the project's data/cv directory."""
    try:
        root = Path(root).resolve()
        expected_base = root / "data" / "cv"
        base = expected_base.resolve()
        if base != expected_base:
            return None
        path = (root / rel).resolve()
        return path if path.is_relative_to(base) and path != base else None
    except ValueError:
        return None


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


def clear_draft_cv(root: Path) -> None:
    directory = cv_target(root, DRAFT_CV_KEY, "placeholder").parent
    if directory.exists():
        for path in directory.iterdir():
            path.unlink()
        directory.rmdir()


def write_draft_cv(root: Path, filename: str, data: bytes) -> Path:
    target = cv_target(root, DRAFT_CV_KEY, filename)
    clear_draft_cv(root)
    write_cv_atomic(target, data)
    return target


def read_draft_cv(root: Path, filename: str) -> bytes | None:
    target = cv_target(root, DRAFT_CV_KEY, filename)
    try:
        return target.read_bytes()
    except FileNotFoundError:
        return None


def archive_profile_version(root, key, profile_path, now=None):
    """Copy a profile version into a uniquely named archive directory."""
    root = Path(root).resolve()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        raise ValueError("Invalid profile key")
    config = root / "config"
    base = root / "data" / "archive"
    if config.resolve() != config or base.resolve() != base:
        raise ValueError("Profile or archive directory escapes its location")
    source = Path(profile_path)
    if not source.is_absolute():
        source = root / source
    source = source.resolve()
    if not source.is_relative_to(config) or not source.is_file():
        raise ValueError("Profile path is outside config or is not a file")
    base.mkdir(parents=True, exist_ok=True)
    stem = f"{key}_{(now or datetime.now()).strftime('%Y%m%d_%H%M%S')}"
    archive = base / stem
    suffix = 2
    while True:
        try:
            archive.mkdir()
            break
        except FileExistsError:
            archive = base / f"{stem}_{suffix}"
            suffix += 1
    shutil.copy2(source, archive / source.name)
    return archive


def plan_profile_archive(root, key, profile, remaining, now=None):
    """Choose an archive and its file moves without modifying the filesystem."""
    root = Path(root).resolve()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        raise ValueError("Invalid profile key")
    config = (root / "config").resolve()
    cv_base = (root / "data" / "cv").resolve()
    if config != root / "config" or cv_base != root / "data" / "cv":
        raise ValueError("Profile or CV directory escapes its location")
    cv_dir = root / "data" / "cv" / key
    if cv_dir.resolve() != cv_base / key:
        raise ValueError("CV directory escapes its key")
    archive_base = root / "data" / "archive"
    if archive_base.resolve() != root / "data" / "archive":
        raise ValueError("Archive directory escapes its location")
    stem = f"{key}_{(now or datetime.now()).strftime('%Y%m%d_%H%M%S')}"
    archive = archive_base / stem
    moves = []
    def folded(path):
        return str(path.resolve()).casefold()
    same_key = any(getattr(b, "key", "").casefold() == key.casefold() for b in remaining)
    cv_folded = folded(cv_dir)
    cv_shared = same_key or any(
        getattr(b, "cv_path", None) and
        (folded(root / b.cv_path) == cv_folded or
         folded(root / b.cv_path).startswith(cv_folded + os.sep.casefold()))
        for b in remaining
    )
    profile_path = Path(profile)
    if not profile_path.is_absolute() and ".." not in profile_path.parts:
        source = root / profile_path
        resolved = source.resolve()
        shared = same_key or any(folded(root / b.profile) == folded(resolved) for b in remaining)
        if (resolved.is_relative_to(config) and
                folded(resolved) in {folded(config / f"profile.{key}.yaml"),
                                     folded(config / f"profile.{key}.local.yaml")} and not shared):
            if source.is_file():
                moves.append((source, archive / source.name))
    if not cv_shared and cv_dir.exists():
        if not cv_dir.is_dir():
            raise ValueError("CV path is not a directory")
        for source in sorted(cv_dir.rglob("*")):
            if source.is_symlink() or not source.resolve().is_relative_to(cv_dir.resolve()):
                raise ValueError(f"Unsafe CV path: {source}")
            if source.is_file():
                moves.append((source, archive / "cv" / source.relative_to(cv_dir)))
            elif not source.is_dir():
                raise ValueError(f"Unsupported CV path: {source}")
    return archive, moves, None if cv_shared else cv_dir


def execute_profile_archive(archive, moves, cv_dir):
    """Move files one at a time; exceptions leave all unmoved files in place."""
    if not moves:
        return []
    archive.parent.mkdir(parents=True, exist_ok=True)
    planned = archive
    suffix = 2
    while True:
        try:
            archive.mkdir(exist_ok=False)
            break
        except FileExistsError:
            archive = planned.with_name(f"{planned.name}_{suffix}")
            suffix += 1
    moved = []
    for source, destination in moves:
        destination = archive / destination.relative_to(planned)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            raise FileExistsError(destination)
        shutil.move(str(source), str(destination))
        moved.append((source, destination))
    if cv_dir is not None and cv_dir.exists():
        for directory in sorted((p for p in cv_dir.rglob("*") if p.is_dir()),
                                key=lambda p: len(p.parts), reverse=True):
            directory.rmdir()
        cv_dir.rmdir()
    return moved

"""Check public source symbols against the module documentation."""

import argparse
import ast
import re
from pathlib import Path


def source_files(root: Path) -> list[Path]:
    parts = (path for path in root.glob("part_*/**/*.py") if "__pycache__" not in path.parts)
    return sorted([*root.glob("core/*.py"), *parts, root / "main.py"])


def collect_symbols(root: Path) -> set[tuple[str, str]]:
    symbols = set()
    for path in source_files(root):
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        relative = path.relative_to(root).as_posix()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if not node.name.startswith("_"):
                    symbols.add((relative, node.name))
                if isinstance(node, ast.ClassDef) and node.name in {"DB", "TextGen", "Notifier"}:
                    for method in node.body:
                        if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            if not method.name.startswith("_"):
                                symbols.add((relative, method.name))
    return symbols


def covered(name: str, corpus: str) -> bool:
    return re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", corpus) is not None


def check(root: Path, map_path: Path | None = None) -> int:
    if not (root / "core").is_dir():
        print("ERROR: core/ directory not found")
        return 1
    if not any(path.is_dir() for path in root.glob("part_*")):
        print("ERROR: no part_* directories found")
        return 1
    symbols = collect_symbols(root)
    if not symbols:
        print("ERROR: no source symbols collected")
        return 1
    doc_files = sorted(root.glob("docs/modules/*.md"))
    if not doc_files:
        print("ERROR: no docs/modules/*.md files found")
        return 1
    corpus = "\n".join(
        path.read_text(encoding="utf-8-sig") for path in doc_files
    )
    allow_path = root / "docs/modules/_drift_allow.txt"
    allowed = set()
    if allow_path.exists():
        for number, line in enumerate(allow_path.read_text(encoding="utf-8-sig").splitlines(), 1):
            entry = line.partition("#")[0].strip()
            if entry:
                if ":" not in entry:
                    print(f"ERROR: bad allowlist line {number}: {entry}")
                    return 1
                path, name = entry.rsplit(":", 1)
                allowed.add((path.replace("\\", "/").removeprefix("./"), name))

    stale = {entry for entry in allowed if entry not in symbols or covered(entry[1], corpus)}
    for path, name in sorted(stale):
        reason = "no longer exists" if (path, name) not in symbols else "covered by docs"
        print(f"WARNING: stale allowlist entry {path}:{name} ({reason})")

    missing = sorted(entry for entry in symbols if entry not in allowed and not covered(entry[1], corpus))
    previous = None
    for path, name in missing:
        if path != previous:
            print(f"{path}:")
            previous = path
        print(f"  {name}")

    missing_map = []
    if map_path is not None:
        map_text = map_path.read_text(encoding="utf-8-sig")
        names = {path.stem for path in root.glob("core/*.py")}
        names.update(path.name for path in root.glob("part_*") if path.is_dir())
        missing_map = sorted(name for name in names if not covered(name, map_text))
        if missing_map:
            print("Missing from map:")
            for name in missing_map:
                print(f"  {name}")
    if missing or missing_map:
        return 1
    print(f"OK: docs drift check passed ({len(symbols)} symbols, {len(allowed)} allowlisted)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--map", type=Path, dest="map_path", help="local HTML system map")
    args = parser.parse_args()
    return check(Path(__file__).resolve().parent.parent, args.map_path)


if __name__ == "__main__":
    raise SystemExit(main())

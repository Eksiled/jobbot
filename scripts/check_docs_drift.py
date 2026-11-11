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


META_CALLS = {"get_meta", "set_meta", "del_meta", "delete_meta", "_read_json", "_save_json"}
_CALLBACK = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,29}:")


def _leading_str(node: ast.AST) -> str | None:
    """Constant string, or the constant head of an f-string."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values:
        head = node.values[0]
        if isinstance(head, ast.Constant) and isinstance(head.value, str):
            return head.value
    return None


def _callback_prefix(value: str | None) -> str | None:
    match = _CALLBACK.match(value or "")
    return match.group(0) if match else None


def collect_facts(root: Path) -> dict[str, set[tuple[str, str]]]:
    """Facts the symbol check cannot see: button callback prefixes, kv keys, config fields."""
    facts: dict[str, set[tuple[str, str]]] = {"callback": set(), "kv": set(), "config": set()}
    for path in source_files(root):
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        relative = path.relative_to(root).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "callback_data":
                prefix = _callback_prefix(_leading_str(node.value))
                if prefix:
                    facts["callback"].add((relative, prefix))
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (isinstance(func, ast.Attribute) and func.attr == "startswith"
                    and isinstance(func.value, ast.Attribute) and func.value.attr == "data" and node.args):
                prefix = _callback_prefix(_leading_str(node.args[0]))
                if prefix:
                    facts["callback"].add((relative, prefix))
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name in META_CALLS:
                candidates = [kw.value for kw in node.keywords if kw.arg == "key"] + list(node.args)
                for arg in candidates:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        if arg.value.strip():
                            facts["kv"].add((relative, arg.value))
                        break
        if relative == "core/config.py":
            for cls in tree.body:
                if isinstance(cls, ast.ClassDef):
                    for stmt in cls.body:
                        if (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
                                and not stmt.target.id.startswith("_")):
                            facts["config"].add((relative, stmt.target.id))
    return facts


def covered(name: str, corpus: str) -> bool:
    if name.endswith(":"):
        return re.search(rf"(?<![\w]){re.escape(name)}", corpus) is not None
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
                if ":" not in entry.removesuffix(":"):
                    print(f"ERROR: bad allowlist line {number}: {entry}")
                    return 1
                if entry.endswith(":"):   # callback prefix entry, e.g. core/x.py:psd:
                    path, name = entry[:-1].rsplit(":", 1)
                    name += ":"
                else:
                    path, name = entry.rsplit(":", 1)
                allowed.add((path.replace("\\", "/").removeprefix("./"), name))

    facts = collect_facts(root)
    known = symbols.union(*facts.values())
    stale = {entry for entry in allowed if entry not in known or covered(entry[1], corpus)}
    for path, name in sorted(stale):
        reason = "no longer exists" if (path, name) not in known else "covered by docs"
        print(f"WARNING: stale allowlist entry {path}:{name} ({reason})")

    missing = sorted(entry for entry in symbols if entry not in allowed and not covered(entry[1], corpus))
    previous = None
    for path, name in missing:
        if path != previous:
            print(f"{path}:")
            previous = path
        print(f"  {name}")

    titles = {"callback": "Undocumented button callback prefixes:", "kv": "Undocumented kv keys:",
              "config": "Undocumented config fields:"}
    missing_facts = 0
    for kind, entries in facts.items():
        absent = sorted(entry for entry in entries if entry not in allowed and not covered(entry[1], corpus))
        if absent:
            print(titles[kind])
            for path, name in absent:
                print(f"  {path}:{name}")
            missing_facts += len(absent)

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
    if missing or missing_facts or missing_map:
        return 1
    fact_count = sum(len(entries) for entries in facts.values())
    print(f"OK: docs drift check passed ({len(symbols)} symbols, {fact_count} facts, {len(allowed)} allowlisted)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--map", type=Path, dest="map_path", help="local HTML system map")
    args = parser.parse_args()
    return check(Path(__file__).resolve().parent.parent, args.map_path)


if __name__ == "__main__":
    raise SystemExit(main())

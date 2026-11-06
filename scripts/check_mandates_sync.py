"""Check that the process mandates match in the two instruction files."""

import difflib
import sys
from pathlib import Path


def extract_block(text: str) -> list[str]:
    lines = text.splitlines()
    begins = [index for index, line in enumerate(lines) if "MANDATES-SYNC:BEGIN" in line]
    ends = [index for index, line in enumerate(lines) if "MANDATES-SYNC:END" in line]
    if len(begins) != 1:
        raise ValueError(f"expected exactly one MANDATES-SYNC:BEGIN marker, found {len(begins)}")
    if len(ends) != 1:
        raise ValueError(f"expected exactly one MANDATES-SYNC:END marker, found {len(ends)}")
    if ends[0] <= begins[0]:
        raise ValueError("END marker appears before BEGIN marker")
    return [inner.rstrip() for inner in lines[begins[0] + 1:ends[0]]]


def check(root: Path) -> int:
    blocks = []
    for filename in ("CLAUDE.md", "AGENTS.md"):
        try:
            blocks.append(extract_block((root / filename).read_text(encoding="utf-8")))
        except ValueError as exc:
            print(f"ERROR: {filename}: {exc}", file=sys.stderr)
            return 2
    if blocks[0] == blocks[1]:
        print("OK: mandates block in sync (CLAUDE.md == AGENTS.md)")
        return 0
    print("\n".join(difflib.unified_diff(
        blocks[0], blocks[1], fromfile="CLAUDE.md", tofile="AGENTS.md", lineterm=""
    )))
    return 1


def main() -> int:
    return check(Path(__file__).resolve().parent.parent)


if __name__ == "__main__":
    raise SystemExit(main())

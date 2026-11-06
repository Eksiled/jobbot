import importlib.util
from pathlib import Path

import pytest

repo_root = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "check_mandates_sync", repo_root / "scripts" / "check_mandates_sync.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
extract_block = module.extract_block
check = module.check


def test_extract_block_strips_trailing_whitespace():
    text = "before\n<!-- MANDATES-SYNC:BEGIN -->\n  first  \nsecond\t\n<!-- MANDATES-SYNC:END -->\nafter"
    assert extract_block(text) == ["  first", "second"]


@pytest.mark.parametrize("text", [
    "no markers",
    "MANDATES-SYNC:BEGIN\ncontent",
    "MANDATES-SYNC:END\nMANDATES-SYNC:BEGIN",
])
def test_extract_block_rejects_invalid_markers(text):
    with pytest.raises(ValueError):
        extract_block(text)


@pytest.mark.parametrize(("text", "marker"), [
    ("MANDATES-SYNC:BEGIN\nMANDATES-SYNC:END\nMANDATES-SYNC:BEGIN", "BEGIN"),
    ("MANDATES-SYNC:BEGIN\nMANDATES-SYNC:END\nMANDATES-SYNC:END", "END"),
])
def test_extract_block_rejects_duplicate_markers(text, marker):
    with pytest.raises(ValueError, match=f"expected exactly one MANDATES-SYNC:{marker} marker, found 2"):
        extract_block(text)


def test_blocks_compare_by_inner_content():
    first = extract_block("outside\nMANDATES-SYNC:BEGIN\nsame  \nMANDATES-SYNC:END")
    same = extract_block("MANDATES-SYNC:BEGIN\nsame\nMANDATES-SYNC:END\noutside")
    different = extract_block("MANDATES-SYNC:BEGIN\ndifferent\nMANDATES-SYNC:END")
    assert first == same
    assert first != different


def test_real_repo_mandates_are_in_sync():
    assert check(repo_root) == 0

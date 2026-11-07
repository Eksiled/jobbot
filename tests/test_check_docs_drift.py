"""Tests for the dependency-free documentation drift checker."""

from scripts.check_docs_drift import check, collect_symbols


def write(root, name, text, encoding="utf-8"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding=encoding)
    return path


def test_symbols_and_whole_word(tmp_path, capsys):
    (tmp_path / "part_demo").mkdir()
    write(tmp_path, "core/example.py", "def run(): pass\nasync def done(): pass\n"
          "def _private(): pass\nclass DB:\n    def get(self): pass\n"
          "    def __init__(self): pass\n", encoding="utf-8-sig")
    write(tmp_path, "docs/modules/example.md", "running done DB get")
    assert collect_symbols(tmp_path) == {
        ("core/example.py", "run"), ("core/example.py", "done"),
        ("core/example.py", "DB"), ("core/example.py", "get"),
    }
    assert check(tmp_path) == 1
    assert "  run" in capsys.readouterr().out
    write(tmp_path, "docs/modules/example.md", "run done DB get")
    assert check(tmp_path) == 0


def test_allowlist_and_stale_warnings(tmp_path, capsys):
    (tmp_path / "core").mkdir()
    (tmp_path / "part_demo").mkdir()
    write(tmp_path, "main.py", "def hidden(): pass\ndef documented(): pass\n")
    write(tmp_path, "docs/modules/example.md", "documented")
    write(tmp_path, "docs/modules/_drift_allow.txt", "# comment\nmain.py:hidden # folded\n"
          "main.py:documented # now covered\nmain.py:removed # deleted\n")
    assert check(tmp_path) == 0
    output = capsys.readouterr().out
    assert "main.py:documented (covered by docs)" in output
    assert "main.py:removed (no longer exists)" in output
    assert "main.py:hidden (" not in output


def test_map(tmp_path, capsys):
    write(tmp_path, "core/example.py", "def run(): pass\n")
    write(tmp_path, "part_demo/worker.py", "")
    write(tmp_path, "docs/modules/example.md", "run")
    map_path = write(tmp_path, "map.html", "<p>example</p>")
    assert check(tmp_path) == 0
    assert check(tmp_path, map_path) == 1
    assert "part_demo" in capsys.readouterr().out
    write(tmp_path, "map.html", "<p>example part_demo</p>")
    assert check(tmp_path, map_path) == 0


def test_map_requires_whole_names(tmp_path, capsys):
    write(tmp_path, "core/example.py", "def run(): pass\n")
    (tmp_path / "part_demo").mkdir()
    write(tmp_path, "docs/modules/example.md", "run")
    map_path = write(tmp_path, "map.html", "example_extra part_demo_extra")
    assert check(tmp_path, map_path) == 1
    output = capsys.readouterr().out
    assert "  example\n" in output
    assert "  part_demo\n" in output


def test_bad_allowlist_line_reports_error(tmp_path, capsys):
    write(tmp_path, "core/example.py", "def run(): pass\n")
    (tmp_path / "part_demo").mkdir()
    write(tmp_path, "docs/modules/example.md", "run")
    write(tmp_path, "docs/modules/_drift_allow.txt", "# comment\n\ninvalid entry # comment\n")
    assert check(tmp_path) == 1
    assert capsys.readouterr().out == "ERROR: bad allowlist line 3: invalid entry\n"


def test_nested_part_modules_exclude_pycache(tmp_path):
    write(tmp_path, "part_demo/nested/deeper/worker.py", "def nested(): pass\n")
    write(tmp_path, "part_demo/nested/__pycache__/ignored.py", "def ignored(): pass\n")
    assert collect_symbols(tmp_path) == {("part_demo/nested/deeper/worker.py", "nested")}


def test_missing_inputs_fail_closed(tmp_path, capsys):
    assert check(tmp_path) == 1
    assert "core/ directory not found" in capsys.readouterr().out
    (tmp_path / "core").mkdir()
    write(tmp_path, "part_fake", "")
    assert check(tmp_path) == 1
    assert "no part_* directories" in capsys.readouterr().out
    (tmp_path / "part_demo").mkdir()
    assert check(tmp_path) == 1
    assert "no source symbols" in capsys.readouterr().out
    write(tmp_path, "main.py", "def run(): pass\n")
    assert check(tmp_path) == 1
    assert "no docs/modules/*.md files" in capsys.readouterr().out


def test_allowlist_paths_are_normalized(tmp_path, capsys):
    write(tmp_path, "core/example.py", "def hidden(): pass\n")
    (tmp_path / "part_demo").mkdir()
    write(tmp_path, "docs/modules/example.md", "other")
    write(tmp_path, "docs/modules/_drift_allow.txt", ".\\core\\example.py:hidden\n")
    assert check(tmp_path) == 0
    assert "WARNING" not in capsys.readouterr().out

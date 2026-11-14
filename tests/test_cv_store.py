from datetime import datetime
from types import SimpleNamespace

import pytest

from core.cv_store import (
    clear_draft_cv,
    cv_rel_path,
    cv_target,
    execute_profile_archive,
    is_windows_reserved,
    plan_profile_archive,
    read_draft_cv,
    safe_cv_filename,
    write_cv_atomic,
    write_draft_cv,
)


def test_draft_cv_replaces_previous_file_and_clears(tmp_path):
    assert read_draft_cv(tmp_path, "first.pdf") is None
    first = write_draft_cv(tmp_path, "first.pdf", b"first")
    assert read_draft_cv(tmp_path, "first.pdf") == b"first"
    second = write_draft_cv(tmp_path, "second.pdf", b"second")
    assert not first.exists() and second.read_bytes() == b"second"
    with pytest.raises(ValueError):
        read_draft_cv(tmp_path, "../outside")
    clear_draft_cv(tmp_path)
    clear_draft_cv(tmp_path)
    assert not second.parent.exists()


@pytest.mark.parametrize("name,suffix,expected", [
    ("../../etc/passwd.docx", ".docx", "passwd.docx"),
    (r"..\..\x.pdf", ".pdf", "x.pdf"),
    (r"C:\evil\cv.docx", ".docx", "cv.docx"),
    ("CON.docx", ".docx", "_CON.docx"),
    ("nul", ".txt", "_nul.txt"),
    ("com1.pdf", ".pdf", "_com1.pdf"),
    ("lpt9", ".md", "_lpt9.md"),
    ("CoM¹.pdf", ".pdf", "_CoM¹.pdf"),
    ("lpt².txt", ".txt", "_lpt².txt"),
    ("a\u202eb\u200b.txt", ".txt", "ab.txt"),
    ("name. . .", ".txt", "name.txt"),
    ("a\x00b\n.txt", ".txt", "ab.txt"),
    ('a<>:"|?*b.txt', ".txt", "ab.txt"),
    ("Иван_Примеров_CV.docx", ".docx", "Иван_Примеров_CV.docx"),
    ("", ".pdf", "cv.pdf"), (None, ".txt", "cv.txt"),
    ("name.pdf", ".docx", "name.docx"),
    (".docx", ".docx", "cv.docx"),
    (".resume.pdf", ".pdf", "resume.pdf"),
    ("...docx", ".docx", "cv.docx"),
])
def test_safe_filename(name, suffix, expected):
    assert safe_cv_filename(name, suffix) == expected


@pytest.mark.parametrize("name", ["COM¹", "com²", "Com³", "LPT¹", "lpt²", "LpT³"])
def test_superscript_reserved_names(name):
    assert is_windows_reserved(name)
    assert safe_cv_filename(name + ".pdf", ".pdf") == "_" + name + ".pdf"


def test_long_name_and_target(tmp_path):
    name = safe_cv_filename("a" * 200 + ".pdf", ".pdf")
    assert len(name) == 120 and name.endswith(".pdf")
    path = cv_target(tmp_path, "lead", name)
    assert cv_rel_path(tmp_path, path) == "data/cv/lead/" + name
    write_cv_atomic(path, b"data")
    assert path.read_bytes() == b"data"
    with pytest.raises(ValueError):
        cv_target(tmp_path, "lead", "../escape")
    with pytest.raises(ValueError):
        cv_target(tmp_path, "../escape", "cv.txt")


def test_atomic_write_cleans_temporary_file_on_failure(tmp_path, monkeypatch):
    def fail(*args):
        raise OSError("replace failed")
    monkeypatch.setattr("core.cv_store.os.replace", fail)
    path = tmp_path / "cv" / "cv.txt"
    with pytest.raises(OSError):
        write_cv_atomic(path, b"cv")
    assert list(path.parent.iterdir()) == []


def test_archive_collision_and_other_cv_untouched(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    profile = config / "profile.pm.yaml"
    profile.write_text("profile")
    cv = tmp_path / "data/cv/pm"
    cv.mkdir(parents=True)
    (cv / "one.txt").write_text("one")
    (cv / "two.txt").write_text("two")
    other = tmp_path / "data/cv/hr"
    other.mkdir()
    (other / "cv.txt").write_text("other")
    collision = tmp_path / "data/archive/pm_20260102_030405"
    collision.mkdir(parents=True)
    (collision / "keep").write_text("keep")
    archive, moves, cv_dir = plan_profile_archive(
        tmp_path, "pm", "config/profile.pm.yaml", [], datetime(2026, 1, 2, 3, 4, 5))
    moved = execute_profile_archive(archive, moves, cv_dir)
    archive = collision.with_name(collision.name + "_2")
    assert moved[0][1].parent == archive
    assert (archive / profile.name).read_text() == "profile"
    assert (archive / "cv/one.txt").read_text() == "one"
    assert (archive / "cv/two.txt").read_text() == "two"
    assert not profile.exists() and not cv.exists()
    assert (other / "cv.txt").read_text() == "other"
    assert (collision / "keep").read_text() == "keep"


@pytest.mark.parametrize("name", ["profile.yaml", "profile.local.yaml", "config.yaml", "config.local.yaml"])
def test_protected_profiles_are_not_archived(tmp_path, name):
    config = tmp_path / "config"
    config.mkdir()
    (config / name).write_text("protected")
    archive, moves, cv_dir = plan_profile_archive(tmp_path, "pm", f"config/{name}", [])
    execute_profile_archive(archive, moves, cv_dir)
    assert (config / name).read_text() == "protected"


def test_shared_and_unsafe_profiles_are_not_archived(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    profile = config / "profile.pm.yaml"
    profile.write_text("shared")
    for path, remaining in [("config/profile.pm.yaml", [SimpleNamespace(profile="config/./profile.pm.yaml")]),
                            ("../outside.yaml", []), (str(profile.resolve()), [])]:
        _, moves, _ = plan_profile_archive(tmp_path, "pm", path, remaining)
        assert not moves
    assert profile.read_text() == "shared"


def test_partial_archive_failure_preserves_remaining_files(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    profile = config / "profile.pm.yaml"
    profile.write_text("profile")
    cv = tmp_path / "data/cv/pm"
    cv.mkdir(parents=True)
    (cv / "cv.txt").write_text("cv")
    archive, moves, cv_dir = plan_profile_archive(tmp_path, "pm", "config/profile.pm.yaml", [])
    from core import cv_store
    move = cv_store.shutil.move
    def fail_second(source, destination):
        if source.endswith("cv.txt"):
            raise OSError("move failed")
        return move(source, destination)
    monkeypatch.setattr(cv_store.shutil, "move", fail_second)
    with pytest.raises(OSError, match="move failed"):
        execute_profile_archive(archive, moves, cv_dir)
    assert (archive / profile.name).read_text() == "profile"
    assert (cv / "cv.txt").read_text() == "cv"


def test_other_profile_is_not_archived(tmp_path):
    profile = tmp_path / "config/profile.hr.yaml"
    profile.parent.mkdir()
    profile.write_text("hr")
    archive, moves, cv_dir = plan_profile_archive(tmp_path, "pm", "config/profile.hr.yaml", [])
    assert execute_profile_archive(archive, moves, cv_dir) == []
    assert profile.read_text() == "hr"
    assert not archive.exists()


def test_case_alias_key_preserves_profile_and_cv(tmp_path):
    profile = tmp_path / "config/profile.pm.yaml"
    profile.parent.mkdir()
    profile.write_text("profile")
    cv = tmp_path / "data/cv/pm/cv.txt"
    cv.parent.mkdir(parents=True)
    cv.write_text("cv")
    remaining = [SimpleNamespace(key="PM", profile="config/other.yaml", cv_path=None)]
    archive, moves, cv_dir = plan_profile_archive(tmp_path, "pm", "config/profile.pm.yaml", remaining)
    assert execute_profile_archive(archive, moves, cv_dir) == []
    assert profile.exists() and cv.exists() and not archive.exists()


def test_case_alias_paths_preserve_shared_files(tmp_path):
    profile = tmp_path / "config/profile.pm.yaml"
    profile.parent.mkdir()
    profile.write_text("profile")
    cv = tmp_path / "data/cv/pm/cv.txt"
    cv.parent.mkdir(parents=True)
    cv.write_text("cv")
    remaining = [SimpleNamespace(key="other", profile="config/PROFILE.PM.YAML",
                                 cv_path="data/cv/PM/CV.TXT")]
    archive, moves, cv_dir = plan_profile_archive(tmp_path, "pm", "config/profile.pm.yaml", remaining)
    assert execute_profile_archive(archive, moves, cv_dir) == []
    assert profile.exists() and cv.exists() and not archive.exists()


def test_archive_collision_after_planning(tmp_path):
    profile = tmp_path / "config/profile.pm.yaml"
    profile.parent.mkdir()
    profile.write_text("profile")
    archive, moves, cv_dir = plan_profile_archive(tmp_path, "pm", "config/profile.pm.yaml", [])
    archive.mkdir(parents=True)
    moved = execute_profile_archive(archive, moves, cv_dir)
    actual = archive.with_name(archive.name + "_2")
    assert moved == [(profile, actual / profile.name)]
    assert (actual / profile.name).read_text() == "profile"

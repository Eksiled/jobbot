import pytest

from core.cv_store import (
    cv_rel_path,
    cv_target,
    is_windows_reserved,
    safe_cv_filename,
    write_cv_atomic,
)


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
    ("Виктор_Сафонов_CV.docx", ".docx", "Виктор_Сафонов_CV.docx"),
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

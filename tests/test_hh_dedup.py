from datetime import UTC, datetime, timedelta

from core.db import DB
from core.hh_dedup import hh_canonical_key, renormalize_canonical_key


def test_canonical_key_normalizes_whitespace_case_and_legal_form():
    assert hh_canonical_key("ООО\xa0СтарСити", " РЕКРУТЕР\tфрилансер ") == (
        hh_canonical_key("старсити", "рекрутер фрилансер")
    )
    for form in ("ооо", "оао", "зао", "пао", "ао", "ип", "нко", "ано"):
        assert hh_canonical_key(form + " X", "HR") == hh_canonical_key("x", "hr")
    assert hh_canonical_key("ипотека", "HR") != hh_canonical_key("отека", "HR")
    assert hh_canonical_key("X", "HR") != hh_canonical_key("X", "Recruiter")


def test_canonical_delivery_window_and_replace(tmp_path):
    db = DB(tmp_path / "db.sqlite")
    try:
        key = "company|title"
        db.mark_hh_canonical_delivered(key)
        assert db.hh_canonical_seen(key, 14)
        old = (datetime.now(UTC) - timedelta(days=15)).isoformat()
        db.conn.execute("UPDATE hh_canonical_delivered SET delivered_at=? WHERE key=?", (old, key))
        db.conn.commit()
        assert not db.hh_canonical_seen(key, 14)
        db.mark_hh_canonical_delivered(key)
        assert db.hh_canonical_seen(key, 14)
    finally:
        db.close()


def test_title_variants_match():
    def key(title):
        return hh_canonical_key("Доксинбокс", title)

    assert len({key(title) for title in (
        "IT-рекрутер", "Рекрутер", "Рекрутер полного цикла", "ИТ-рекрутер",
        "айти-рекрутер", "IT рекрутер", "ит рекрутер", "айти рекрутер",
        "Рекрутер full-cycle", "Рекрутер full cycle", "Рекрутер fullcycle",
        "Рекрутер удаленно", "Рекрутер удалёнка", "Рекрутер удаленка",
        "Рекрутер remote", "Рекрутер (удалённо)",
    )}) == 1
    assert key("HR-менеджер") == key("HR менеджер")
    assert key("Рекрутер / HR менеджер (без поиска)") == key(
        "Рекрутер / HR менеджер( без поиска)"
    )


def test_significant_title_and_company_differences_remain():
    pairs = (
        ("HR BP/HR-Business Partner", "Рекрутер"),
        ("Младший менеджер по подбору персонала", "Менеджер по подбору персонала"),
        ("Ведущий специалист по подбору персонала", "Специалист по подбору персонала"),
        ("Senior Recruiter", "Recruiter"),
        ("Рекрутер-фрилансер (Массовый подбор)",
         "Рекрутер-фрилансер (линейный подбор персонала)"),
    )
    for first, second in pairs:
        assert hh_canonical_key("X", first) != hh_canonical_key("X", second)
    assert hh_canonical_key("X", "Рекрутер") != hh_canonical_key("Y", "Рекрутер")


def test_title_boundaries_fallback_and_idempotence():
    for title in ("Критик", "Recruiter Italy", "itr", "аит", "it"):
        assert hh_canonical_key("X", title) == "x|" + title.lower()
    for title in ("remote", "удалённо", "full-cycle", "()"):
        key = hh_canonical_key("X", title)
        assert key == "x|" + title.lower()
        assert renormalize_canonical_key(key) == key
    for title in ("IT-рекрутер", "IT remote recruiter", "Рекрутер (удалённо)"):
        key = hh_canonical_key("X", title)
        assert renormalize_canonical_key(key) == key


def test_old_canonical_key_is_seen_only_within_window(tmp_path):
    db = DB(tmp_path / "db.sqlite")
    try:
        old_key = "доксинбокс|it-рекрутер"
        key = hh_canonical_key("ООО Доксинбокс", "Рекрутер")
        db.mark_hh_canonical_delivered(old_key)
        assert db.hh_canonical_seen(old_key, 14)
        assert db.hh_canonical_seen(key, 14)
        old = (datetime.now(UTC) - timedelta(days=15)).isoformat()
        db.conn.execute(
            "UPDATE hh_canonical_delivered SET delivered_at=? WHERE key=?", (old, old_key)
        )
        db.conn.commit()
        assert not db.hh_canonical_seen(key, 14)
    finally:
        db.close()


def test_company_with_separator_matches_old_and_exact_keys(tmp_path):
    db = DB(tmp_path / "db.sqlite")
    try:
        stored = hh_canonical_key("A|B", "IT-recruiter")
        db.mark_hh_canonical_delivered(stored)
        assert db.hh_canonical_seen(hh_canonical_key("A|B", "Recruiter"), 14)
        assert db.hh_canonical_seen(stored, 14)
        assert renormalize_canonical_key("a|b|it-recruiter") == stored
    finally:
        db.close()


def test_remote_is_removed_only_as_a_qualifier():
    def key(title):
        return hh_canonical_key("X", title)

    assert key("Remote Sensing Engineer") != key("Sensing Engineer")
    assert key("Recruiter (remote)") == key("Recruiter")
    assert key("Recruiter (remote, full cycle)") == key("Recruiter")
    assert key("Рекрутер, удалённо") == key("Рекрутер")
    assert key("Рекрутер (удалённо)") == key("Рекрутер")
    assert key("Remote, Recruiter") == key("Recruiter")
    assert key("Recruiter (remote sensing)") != key("Recruiter (sensing)")
    for title in ("Remote Sensing Engineer", "Remote, Recruiter", "Recruiter (remote)"):
        normalized = key(title)
        assert renormalize_canonical_key(normalized) == normalized

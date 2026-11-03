from datetime import datetime, timedelta, timezone

from core.db import DB
from core.hh_dedup import hh_canonical_key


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
        old = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat()
        db.conn.execute("UPDATE hh_canonical_delivered SET delivered_at=? WHERE key=?", (old, key))
        db.conn.commit()
        assert not db.hh_canonical_seen(key, 14)
        db.mark_hh_canonical_delivered(key)
        assert db.hh_canonical_seen(key, 14)
    finally:
        db.close()

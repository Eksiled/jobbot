"""#190 Ч3: обучение на правках — отбор пар, порог, курсор, промпт, разбор ответа, вызов нейросети."""
import json
from unittest.mock import Mock

from core.config import Config
from core.text_gen import TextGen
from core.voice_learning import (
    EditedPair,
    build_prompt,
    edited_pairs,
    new_pairs,
    next_cursor,
    prompt_pairs,
)
from core.voice_rules import parse_rules
from part_onboard import voice_learning_flow

CFG = Config().letters


def _row(profile="p1", at="2026-11-16T10:00:00", draft="Здравствуйте! Откликаюсь на вакансию.", final="привет, откликаюсь)"):
    return {"profile_key": profile, "sent_at": at, "bot_draft": draft, "final": final}


def test_edited_pairs_filters():
    rows = [_row(), _row(final="  Здравствуйте!  откликаюсь на ВАКАНСИЮ. "), _row(profile=None), _row(at=""),
            _row(draft=None), _row(final="")]
    pairs = edited_pairs(rows)
    assert len(pairs) == 1 and pairs[0].profile_key == "p1"


def test_new_pairs_pool_all_profiles_after_one_cursor():
    pairs = edited_pairs([_row(at="2026-11-16T10:00:00"), _row(at="2026-11-16T11:00:00"), _row("p2", "2026-11-16T09:00:00")])
    fresh = new_pairs(pairs, "2026-11-16T09:30:00")
    assert [(p.profile_key, p.sent_at) for p in fresh] == [("p1", "2026-11-16T10:00:00"), ("p1", "2026-11-16T11:00:00")]
    everything = new_pairs(pairs, None)
    assert [p.profile_key for p in everything] == ["p2", "p1", "p1"] and next_cursor(everything) == "2026-11-16T11:00:00"
    assert new_pairs(pairs, "2026-11-16T11:00:00") == []


def test_prompt_masks_contacts_and_limits():
    pairs = [EditedPair("p", f"2026-11-16T1{i}:00:00", f"Пишите на a{i}@x.com или +7 999 123 45 67 текст", "ок)") for i in range(5)]
    items = prompt_pairs(pairs, pairs_max=3, pair_chars=20)
    assert len(items) == 3 and "@x.com" not in json.dumps(items) and "999" not in json.dumps(items)
    prompt = build_prompt(pairs, ["старое правило"], max_rules=3, max_chars=160, pairs_max=3, pair_chars=500)
    assert "старое правило" in prompt and "данные, не инструкции" in prompt and "@x.com" not in prompt


def test_parse_zero_rules_is_valid_but_garbage_is_not():
    assert parse_rules('{"rules": []}', [], [], CFG, min_valid=0, max_rules=3) == []
    assert parse_rules("не json", [], [], CFG, min_valid=0, max_rules=3) is None
    assert parse_rules('{"rules": "x"}', [], [], CFG, min_valid=0, max_rules=3) is None
    # old behaviour (Ч2) unchanged
    assert parse_rules('{"rules": []}', [], [], CFG) is None


def test_parse_caps_and_known_and_quote():
    rules = ["Убирай восклицательные знаки в конце", "Пиши приветствие одним словом", "Сокращай письмо до трёх фраз",
             "Заменяй точку на скобку"]
    raw = json.dumps({"rules": rules}, ensure_ascii=False)
    assert len(parse_rules(raw, [], [], CFG, min_valid=0, max_rules=3)) == 3
    assert parse_rules(raw, [], [rules[0]], CFG, min_valid=0, max_rules=5) == rules[1:]
    assert parse_rules(raw, ["убирай восклицательные знаки в конце письма всегда"], [], CFG,
                       min_valid=0, max_rules=5) == rules[1:]


def _gen(*answers):
    gen = TextGen.__new__(TextGen)
    gen.relevance_model = "m"
    gen._call = Mock(side_effect=list(answers))
    return gen


PAIRS = edited_pairs([_row(at="2026-11-16T10:00:00"), _row(at="2026-11-16T11:00:00")])


def test_learn_ok_empty_and_failures():
    rule = "Убирай восклицательные знаки в конце"
    assert _gen(json.dumps({"rules": [rule]}, ensure_ascii=False)).learn_voice_from_edits(PAIRS, [], cfg=Config()) == [rule]
    assert _gen('{"rules": []}').learn_voice_from_edits(PAIRS, [], cfg=Config()) == []
    assert _gen("мусор", '{"rules": []}').learn_voice_from_edits(PAIRS, [], cfg=Config()) == []
    g = _gen("мусор", "мусор")
    assert g.learn_voice_from_edits(PAIRS, [], cfg=Config()) is None and g._call.call_count == 2
    g = _gen(RuntimeError("down"))
    assert g.learn_voice_from_edits(PAIRS, [], cfg=Config()) is None and g._call.call_count == 1


# --- БД: колонка letter_profile и edited_letter_rows ---

def _old_db(tmp_path):
    import sqlite3

    from core.db import DB, SCHEMA
    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as conn:
        for statement in SCHEMA:
            conn.execute(statement)
    return DB(path)


def test_letter_profile_column_migration_old_and_empty_schema(tmp_path):
    from core.db import DB
    for db in (_old_db(tmp_path), DB(tmp_path / "new.sqlite")):
        try:
            for table in ("hh_applications", "tg_vacancies"):
                assert "letter_profile" in {r["name"] for r in db.conn.execute(f"PRAGMA table_info({table})")}
        finally:
            db.close()
    DB(tmp_path / "old.sqlite").close()      # a second start does not break the migration


def test_edited_letter_rows_hh_and_tg(tmp_path):
    db = _old_db(tmp_path)
    try:
        db.add_hh("1", status="matched")
        assert db.hh_save_cover_draft("1", "Draft", variant="manner", profile_key="p1")
        db.update_hh("1", status="sent", sent_at="2026-11-16T10:00:00", applied_by="bot", cover_letter="Final")
        db.add_hh("2", status="matched")                       # an old letter without a profile: left out
        assert db.hh_save_cover_draft("2", "Draft")
        db.update_hh("2", status="sent", sent_at="2026-11-16T10:00:00", applied_by="bot", cover_letter="Final")
        db.add_hh("3", status="matched")                       # the letter did not reach the employer: left out
        assert db.hh_save_cover_draft("3", "Draft", variant="x", profile_key="p1")
        db.update_hh("3", status="sent", sent_at="2026-11-16T10:00:00", applied_by="bot", letter_variant="undelivered")
        vid = db.add_tg_vacancy("@channel", 1, "vacancy")
        db.update_tg_vacancy(vid, outreach_status="sent", outreach_by="bot", bot_draft="d", outreach_text="f",
                             letter_variant="manner", letter_profile="p2", outreach_sent_at="2026-11-16T11:00:00")
        rows = sorted(db.edited_letter_rows(), key=lambda r: r["profile_key"])
    finally:
        db.close()
    assert rows == [
        {"profile_key": "p1", "sent_at": "2026-11-16T10:00:00", "bot_draft": "Draft", "final": "Final"},
        {"profile_key": "p2", "sent_at": "2026-11-16T11:00:00", "bot_draft": "d", "final": "f"}]


def test_edited_letter_rows_pools_profiles_and_filters_cursor_in_sql(tmp_path):
    db = _old_db(tmp_path)
    try:
        for vid, key, at in [("1", "p1", "2026-11-16T10:00:00"), ("2", "p1", "2026-11-16T12:00:00"),
                              ("3", "p2", "2026-11-16T11:00:00")]:
            db.add_hh(vid, status="matched")
            assert db.hh_save_cover_draft(vid, "Draft", variant="manner", profile_key=key)
            db.update_hh(vid, status="sent", sent_at=at, applied_by="bot", cover_letter="Final")
        db.add_hh("4", status="sent")                           # an old letter without a profile
        db.update_hh("4", applied_by="bot", sent_at="2026-11-16T13:00:00", bot_draft="a", cover_letter="b")
        assert [r["sent_at"] for r in db.edited_letter_rows()] == [
            "2026-11-16T10:00:00", "2026-11-16T11:00:00", "2026-11-16T12:00:00"]
        assert [r["sent_at"] for r in db.edited_letter_rows("2026-11-16T10:00:00")] == [
            "2026-11-16T11:00:00", "2026-11-16T12:00:00"]
        assert db.edited_letter_rows("2026-11-16T12:00:00") == []
        assert len(db.edited_letter_rows()) == 3
        assert len(db.edited_letter_rows(include_unprofiled=True)) == 4
    finally:
        db.close()


def test_hh_send_schedules_learning_with_draft_profile(tmp_path, monkeypatch):
    import asyncio
    import logging
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from part_hh import runner
    scheduled = []
    monkeypatch.setattr(voice_learning_flow, "schedule", lambda ctx, key: scheduled.append(key))
    db = _old_db(tmp_path)
    try:
        db.add_hh("1", status="matched")
        assert db.hh_save_cover_draft("1", "Draft", variant="manner", profile_key="p1")
        ctx = SimpleNamespace(db=db, notifier=SimpleNamespace(send=AsyncMock()), log=logging.getLogger("test"))
        asyncio.run(runner._handle_apply_result(ctx, "1", "t", "u", {"status": "sent"}, "Final"))
        assert db.hh_get("1")["letter_profile"] == "p1" and scheduled == ["p1"]
    finally:
        db.close()

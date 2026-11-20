from scripts.smoke_280 import auc, collect_rows, offline_result, recompute


def entry(**over):
    return {"score": 30, "breakdown": [{"name": "role_grade", "weight": 0.5, "value": 1.0},
                          {"name": "format", "weight": 0.5, "value": 0.5}],
            "bonuses": {}, "salary_bonus": {"points": 0}, "cap": 30, **over}


def test_recompute_old_and_new_identity_caps():
    assert recompute(entry()) == 75
    assert recompute(entry(facts={"role_title": "  "})) == 30
    assert recompute(entry(facts={"company_tier": "startup"})) == 75
    assert recompute(entry(facts={"company_model": "product"})) == 75
    assert recompute(entry(facts={"company_tier": "invalid"})) == 30
    assert recompute(entry(cap=70, facts={"role_title": "Role"})) == 70


def test_recompute_legacy_salary_format_and_rounding():
    old = entry(breakdown=[{"name": "role_grade", "weight": 0.5, "value": 1},
                           {"name": "format", "weight": 0.5, "value": 0.5},
                           {"name": "salary", "weight": 0.2, "value": 1}], cap=None)
    del old["salary_bonus"]
    assert recompute(old) == 60
    old["breakdown"][-1]["value"] = 0
    assert recompute(old) == 40
    assert recompute(entry(breakdown=[{"name": "tasks", "weight": 1, "value": 0.505}], cap=None)) == 51


def test_auc_ties_and_empty_classes():
    rows = [{"label": True, "v2": 70}, {"label": True, "v2": 50},
            {"label": False, "v2": 50}, {"label": False, "v2": 80}]
    assert auc(rows) == 0.375
    assert auc(rows[:2]) is None


def test_collect_rows_labels_and_winner():
    import json
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE tg_vacancies (match_scores TEXT, outreach_status TEXT, user_feedback TEXT, is_test INTEGER);
        CREATE TABLE hh_applications (match_scores TEXT, status TEXT);
        CREATE TABLE linkedin_vacancies (match_scores TEXT, status TEXT);
        CREATE TABLE habr_vacancies (match_scores TEXT, status TEXT);
    """)
    scores = json.dumps({"a": {"score": 85, "v2": entry()}, "b": {"score": 20}})
    conn.execute("INSERT INTO tg_vacancies VALUES (?, 'sent', NULL, 0)", (scores,))
    conn.execute("INSERT INTO tg_vacancies VALUES (?, NULL, 'disliked', 0)", (scores,))
    conn.execute("INSERT INTO tg_vacancies VALUES (?, 'sent', NULL, 1)", (scores,))
    conn.execute("INSERT INTO hh_applications VALUES (?, 'declined')", (scores,))
    conn.execute("INSERT INTO linkedin_vacancies VALUES (?, 'applied')", (scores,))
    conn.execute("INSERT INTO habr_vacancies VALUES (?, 'pending')", (scores,))
    broken = json.dumps({"a": {"score": 85, "v2": entry(breakdown=[{"name": "role_grade"}])}})
    conn.execute("INSERT INTO tg_vacancies VALUES (?, 'sent', NULL, 0)", (broken,))
    rows, skipped = collect_rows(conn)
    assert skipped == 1
    assert [row["label"] for row in rows] == [True, False, False, True, None]
    assert all(row["v1"] == 85 and row["v2"] == 75 and row["lost_cap"] for row in rows)
    conn.close()


def test_recompute_rejects_malformed_records():
    for changes in (
        {"breakdown": None}, {"breakdown": [None]},
        {"breakdown": [{"name": "role_grade", "weight": "1", "value": 1}]},
        {"breakdown": [{"name": "role_grade", "weight": 1, "value": "1"}]},
        {"bonuses": []}, {"bonuses": {"x": "1"}},
        {"salary_bonus": []}, {"salary_bonus": {"points": None}},
    ):
        assert recompute(entry(**changes)) is None


def test_offline_thresholds_observational_auc_and_skip():
    from scripts import smoke_live_checks as s

    rows = [
        {"source": "tg", "label": True, "v2": 50, "v1": None, "had_cap": False, "lost_cap": False, "old": True},
        {"source": "tg", "label": False, "v2": 60, "v1": 70, "had_cap": False, "lost_cap": False},
    ]
    result = offline_result(rows, s, 1)
    assert result.status == s.OK
    assert "пропущено битых: 1" in result.detail
    assert "≥50: да 1, нет 1" in result.detail
    assert "≥60: да 0, нет 1" in result.detail
    assert "старые записи без фактов" in result.detail
    assert result.detail.endswith("эталон отчёта §10 (наша установка): без LinkedIn 0.835, TG 0.804; расхождение -0.835 / -0.804")
    assert offline_result([], s).status == s.SKIP


def test_live_requires_identity_for_empty_and_at_least_one_exercise(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from core import config, scoring_v2, text_gen
    from scripts import smoke_280
    from scripts import smoke_live_checks as s

    monkeypatch.setenv("JOBBOT_SMOKE_LLM", "1")
    monkeypatch.setattr(config, "Settings", lambda **kwargs: None)
    monkeypatch.setattr(scoring_v2, "missing_scoring_fields", lambda profile: [])
    monkeypatch.setattr(scoring_v2, "effective_scoring", lambda profile: profile)
    monkeypatch.setattr(scoring_v2, "resolve_preset", lambda cfg, scoring: object())
    monkeypatch.setattr(scoring_v2, "score_v2", lambda facts, scoring, preset: SimpleNamespace(score=50, cap=None))
    install = SimpleNamespace(root=tmp_path, profiles={"p": object()}, cfg=SimpleNamespace(models=None))

    facts = [{"detail_level": "empty"}, {"detail_level": "empty", "role_title": "Recruiter"},
             {"detail_level": "full"}, {}, None]
    generator = SimpleNamespace(extract_match_facts=lambda post, profile: facts.pop(0))
    monkeypatch.setattr(text_gen, "build_textgen", lambda *args, **kwargs: generator)
    results = smoke_280.check_280(install)
    assert [result.status for result in results[1:]] == [s.FAIL, s.OK, s.OK, s.FAIL, s.FAIL, s.OK]
    assert "правило 25в не задето (detail_level=full)" in results[3].detail
    assert "1 из 5" in results[-1].detail

    generator.extract_match_facts = lambda post, profile: {"detail_level": "full"}
    assert smoke_280.check_280(install)[-1].status == s.FAIL

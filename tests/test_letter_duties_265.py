"""#265: выбор строк CV под главные обязанности вакансии (привязка строк к обязанностям в том же ответе)."""
from core import letter_build as lb
from core import letter_gen as lg

FACTS = [lb.Fact(n, t) for n, t in [(1, "Снимал брифы и разбирал спорные ситуации"), (2, "Еженедельный отчёт руководству и ресурсный план"),
                                    (3, "Онбординг новых сотрудников до выхода"), (4, "Полный цикл подбора от брифа до оффера"),
                                    (5, "Прямой поиск кандидатов в профессиональных сетях")]]


def test_parse_select_new_format_keeps_duties_in_order():
    reply = ('{"duties": [{"duty": "подбор", "lines": [4, 5]}, {"duty": "онбординг", "lines": [3]}, {"duty": "отчёты", "lines": []}],'
             ' "score": 70, "adjacent": false, "groups": [[4, 5]]}')
    sel = lg.parse_select(reply)
    assert sel.duties == [("подбор", [4, 5]), ("онбординг", [3]), ("отчёты", [])]
    assert sel.numbers == [4, 5, 3] and sel.score == 70 and sel.adjacent is False and sel.groups == [[4, 5]]


def test_parse_select_old_format_without_duties_works_as_before():
    sel = lg.parse_select('{"lines": [1, 2], "score": 55, "adjacent": true, "groups": []}')
    assert sel.numbers == [1, 2] and sel.duties == [] and sel.score == 55 and sel.adjacent is True


def test_parse_select_broken_duties_do_not_drop_the_rest():
    sel = lg.parse_select('{"duties": "oops", "lines": [2], "score": 40}')
    assert sel.numbers == [2] and sel.duties == [] and sel.score == 40
    sel = lg.parse_select('{"duties": [1, {"duty": "x", "lines": "7"}, {"duty": "y", "lines": ["3", "a"]}], "score": 10}')
    assert sel.duties == [("x", []), ("y", [3])] and sel.numbers == [3]
    assert lg.parse_select("не json") == lg.Selection([], 0.0, None, [])
    assert lg.parse_select('{"duties": [{"duty": "x", "lines": [1]}], "score": "abc"}').numbers == []      # битая оценка — как раньше, пусто


def test_select_prompt_asks_for_duties_and_binding():
    p = lg.select_prompt("текст вакансии", "HR", FACTS, "Recruiter", 3500)
    assert "3-5 ГЛАВНЫХ обязанностей" in p and '"duties"' in p and "НЕ включай" in p


def test_order_by_duties_one_per_duty_first_by_importance():
    # универсальная строка 1 закрывает все обязанности, но на каждую обязанность берётся своя
    order = lb.order_by_duties([4, 1, 3, 5], [[4, 1], [1, 3], [5]])
    assert order == [4, 1, 5, 3]      # 4 → обязанность 1; 1 → обязанность 2 (3 названа позже); 5 → обязанность 3; остаток — 3


def test_order_by_duties_drops_lines_outside_duties_and_falls_back_without_binding():
    assert lb.order_by_duties([1, 2, 3], [[3], [2]]) == [3, 2]      # строка 1 не закрывает ни одной обязанности
    assert lb.order_by_duties([1, 2, 3], []) == [1, 2, 3]
    assert lb.order_by_duties([1, 2, 3], [[], []]) == [1, 2, 3]      # привязка пустая — порядок нейросети, не «ничего не подходит»


def test_rank_evidence_follows_duties_not_universal_pair():
    got = lb.rank_evidence([1, 2, 3, 4], FACTS, duties=[[4], [3], [2]])
    assert [f.number for f in got] == [4, 3, 2]
    assert [f.number for f in lb.rank_evidence([1, 2, 3, 4], FACTS)] == [1, 2, 3, 4]      # без привязки — как раньше


def test_smoke_report_goes_to_repo_docs_and_fixture_is_parseable():
    import importlib.util
    import pathlib
    spec = importlib.util.spec_from_file_location("smoke_262", pathlib.Path(__file__).resolve().parent.parent / "scripts" / "smoke_262.py")
    sm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sm)
    assert sm.report_path("x.md") == sm.REPO / "docs" / "x.md" and sm.report_path("").parent == sm.REPO / "docs"
    assert sm.report_path(str(sm.REPO / "y.md")) == sm.REPO / "y.md"
    assert any(f["n"] == 139623139 and f["kind"] == "HH" and f["text"] for f in sm.FIXTURES)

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
    assert sel.duties == (("подбор", [4, 5]), ("онбординг", [3]), ("отчёты", []))
    assert sel.numbers == [4, 5, 3] and sel.score == 70 and sel.adjacent is False and sel.groups == [[4, 5]]


def test_parse_select_old_format_without_duties_works_as_before():
    sel = lg.parse_select('{"lines": [1, 2], "score": 55, "adjacent": true, "groups": []}')
    assert sel.numbers == [1, 2] and sel.duties == () and sel.score == 55 and sel.adjacent is True


def test_parse_select_broken_duties_do_not_drop_the_rest():
    sel = lg.parse_select('{"duties": "oops", "lines": [2], "score": 40}')
    assert sel.numbers == [2] and sel.duties == () and sel.score == 40
    sel = lg.parse_select('{"duties": [1, {"duty": "x", "lines": "7"}, {"duty": "y", "lines": ["3", "a"]}], "score": 10}')
    assert sel.duties == (("x", []), ("y", [3])) and sel.numbers == [3]
    assert lg.parse_select("не json") == lg.Selection([], 0.0, None, [])
    assert lg.parse_select('{"duties": [{"duty": "x", "lines": [1]}], "score": "abc"}').numbers == [1]      # битая оценка не стирает строки (класс B)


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


def test_rank_evidence_ignores_invented_numbers_in_binding():
    # привязка целиком из несуществующих номеров — не «ничего не подходит», а порядок нейросети
    assert [f.number for f in lb.rank_evidence([4, 3], FACTS, duties=[[99], [100]])] == [4, 3]
    assert [f.number for f in lb.rank_evidence([4, 3, 1], FACTS, duties=[[99, 3], [100]])] == [3]      # часть привязки жива — строго по ней


def test_parse_select_truncated_json_salvages_whole_pairs_and_warns(caplog):
    cut = ('{"duties": [{"duty": "подбор", "lines": [4, 5]}, {"duty": "онбординг", "lines": [3]}, {"duty": "отчёты", "lines": [2')
    with caplog.at_level("WARNING", logger="jobbot"):
        sel = lg.parse_select(cut)
    assert sel.duties == (("подбор", [4, 5]), ("онбординг", [3])) and sel.numbers == [4, 5, 3]
    assert any("не разобран целиком" in r.message for r in caplog.records)
    tail = lg.parse_select('{"lines": [1, 2], "score": 62, "adjacent": tru')
    assert tail.numbers == [1, 2] and tail.score == 62 and tail.adjacent is None
    assert lg.parse_select('{"duties": [{"duty": "x", "lin').numbers == []


def _generate(reply, mask=lambda t: t):
    import random
    from datetime import date

    from core.config import Config
    from core.text_gen import _letters_cfg
    cv = chr(10).join(["Снимал брифы с нанимающих руководителей и разбирал спорные ситуации по приоритетам",
                       "Готовил еженедельный отчёт руководству и ресурсный план по загрузке команды",
                       "Выстроил онбординг новых сотрудников: первая неделя, наставник, чек-листы адаптации",
                       "Вёл полный цикл подбора инженеров от запроса заказчика до оффера",
                       "Искал кандидатов напрямую через профессиональные сети и рекомендации знакомых"])

    def call(prompt, max_tokens, temperature=0.4):
        if "выбрать из его резюме" in prompt:
            return reply
        if "проверяешь один абзац" in prompt:
            return '{"ok": true, "issues": []}'
        return "Вёл найм кандидатов."
    return lg.generate(call=call, cfg=_letters_cfg(Config()).builder, name="Иван Петров", headline="Recruiter", cv_texts=[cv],
                       vacancy_text="Ищем рекрутера. Удалённо.", title="Рекрутер", russian=True, manner="", today=date(2026, 11, 18),
                       rng=random.Random(1), mask=mask, leaks=lambda t: [], match_score=90, length="long")


def test_generate_orders_by_duties_and_reports_without_company_names():
    reply = ('{"duties": [{"duty": "подбор", "lines": [4, 1]}, {"duty": "онбординг", "lines": [3, 1]}, {"duty": "отчёты", "lines": [2]}],'
             ' "score": 70, "adjacent": false, "groups": []}')
    res = _generate(reply, mask=lambda t: t.replace("онбординг", "[скрыто]"))
    rep = res.report
    assert rep["named"] == [4, 1, 3, 1, 2]
    assert rep["selected"] == [4, 3, 2, 1]      # по строке на обязанность по важности, универсальная 1 — в конце
    assert rep["duties"][1] == {"duty": "онбординг", "lines": [3, 1]}
    assert all(isinstance(n, int) for n, _ in rep["queue"]) and not any("онбординг" in t for _, t in rep["queue"])      # текст в report — маскированный


def test_generate_truncated_select_reply_still_gives_facts():
    res = _generate('{"duties": [{"duty": "подбор", "lines": [4, 5]}, {"duty": "онб')
    assert res.report["named"] == [4, 5] and res.evidence >= 1


def test_order_by_duties_repeated_number_keeps_first_position_b104():
    # B104: нейросеть назвала [21, 29, 30, 51, 42, 55, 29, 21]; повтор 21/29 не должен сдвигать их позицию в конец
    numbers = [21, 29, 30, 51, 42, 55, 29, 21]
    duties = [[21, 29, 30], [51, 42, 55], [29, 21]]
    order = lb.order_by_duties(numbers, duties)
    assert order[:3] == [21, 51, 29] and order == [21, 51, 29, 30, 42, 55]


def test_rank_evidence_best_line_of_first_duty_is_first_b104():
    texts = {21: "Закрывал десять двадцать вакансий одновременно в найме", 29: "Работал с нанимающими менеджерами над брифами",
             30: "Вёл десятки вакансий параллельно и сроки закрытия", 51: "Полный цикл подбора от брифа до оффера",
             42: "Закрытие вакансий полного цикла в технологических командах", 55: "Подбор специалистов под ключ в стартапах"}
    facts = [lb.Fact(n, t) for n, t in texts.items()]
    got = lb.rank_evidence([21, 29, 30, 51, 42, 55, 29, 21], facts, duties=[[21, 29, 30], [51, 42, 55], [29, 21]])
    assert got[0].number == 21 and 21 in [f.number for f in got]


def test_no_duties_flag_goes_by_role_lines_without_binding_269():
    sel = lg.parse_select('{"duties": [{"duty": "Работа с C-level", "lines": [2]}], "no_duties": true, "lines": [4, 1], "score": 50}')
    assert sel.no_duties is True and sel.duties == () and sel.numbers == [4, 1]      # выдуманные обязанности отброшены, строки — по роли
    assert lb.rank_evidence(sel.numbers, FACTS, groups=sel.groups, duties=[l for _, l in sel.duties])[0].number == 4


def test_empty_duties_mean_no_duties_269():
    sel = lg.parse_select('{"duties": [], "lines": [4], "score": 40}')
    assert sel.no_duties is True and sel.duties == () and sel.numbers == [4]
    sel = lg.parse_select('{"duties": [{"duty": "  ", "lines": [3]}], "score": 40}')      # пустое название обязанности — не обязанность
    assert sel.no_duties is True and sel.duties == ()


def test_normal_reply_is_not_no_duties_269():
    sel = lg.parse_select('{"duties": [{"duty": "подбор", "lines": [4]}], "no_duties": false, "score": 70}')
    assert sel.no_duties is False and sel.duties == (("подбор", [4]),) and sel.numbers == [4]


def test_select_prompt_forbids_cv_duties_and_has_no_duties_flag_269():
    p = lg.select_prompt("Только название", "HRBP", FACTS, "Recruiter", 3500)
    assert "ТОЛЬКО из текста вакансии" in p and '"no_duties": true' in p


def test_old_format_flat_lines_is_not_no_duties_269():
    sel = lg.parse_select('{"lines": [1, 2], "score": 55}')
    assert sel.no_duties is False and sel.numbers == [1, 2]


def test_no_duties_string_true_accepted_269():
    sel = lg.parse_select('{"duties": [{"duty": "из CV", "lines": [2]}], "no_duties": "true", "lines": [4], "score": 50}')
    assert sel.no_duties is True and sel.duties == () and sel.numbers == [4]


def test_salvage_keeps_no_duties_flag_269():
    sel = lg.parse_select('{"duties": [], "no_duties": true, "lines": [4, 1], "score": 40, "adjacent": fa')      # оборван
    assert sel.no_duties is True and sel.numbers == [4, 1] and sel.duties == ()
    sel = lg.parse_select('{"duties": [{"duty": "подбор", "lines": [4]}], "score": 40, "adj')      # без признака — как раньше
    assert sel.no_duties is False and sel.duties == (("подбор", [4]),)


def test_generate_reports_no_duties_269():
    res = _generate('{"duties": [], "no_duties": true, "lines": [4, 1], "score": 60, "adjacent": false, "groups": []}')
    assert res.report["no_duties"] is True and res.report["duties"] == [] and res.report["named"] == [4, 1]
    res = _generate('{"duties": [{"duty": "подбор", "lines": [4]}], "score": 60, "adjacent": false, "groups": []}')
    assert res.report["no_duties"] is False and res.report["duties"] == [{"duty": "подбор", "lines": [4]}]


def test_no_duties_without_role_lines_writes_letter_without_facts_269():
    # решение владельца 1а: обязанностей нет и строк по роли нет - «мало фактов»; строки отброшенных обязанностей не подставляются
    reply = '{"duties": [{"duty": "Работа с C-level", "lines": [2, 1]}], "no_duties": true, "score": 50, "adjacent": false, "groups": []}'
    sel = lg.parse_select(reply)
    assert sel.no_duties is True and sel.numbers == [] and sel.duties == ()
    res = _generate(reply)
    assert res.report["no_duties"] is True and res.report["named"] == [] and res.report["selected"] == []
    assert res.low_facts is True

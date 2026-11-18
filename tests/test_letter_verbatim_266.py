"""#266: перефраз строки отклонён все попытки → абзац почти дословно из самой строки CV (флаг `verbatim_fallback`), а не следующая строка."""
import random
from dataclasses import replace
from datetime import date

from core import letter_build as lb

TODAY = date(2026, 11, 18)
STRONG = "закрыл позиции топ-менеджмента для руководителей, директоров, партнёров крупных клиентов"
WEAK = "Вёл сорсинг кандидатов и проводил первичные интервью для команды"


def _run(cv, paraphrase, cfg=None, leaks=None, mask=None, want=1):
    facts = lb.cv_facts(cv)
    return lb.build_letter(
        russian=True, name="Иван", headline="Recruiter", cv_text=cv, vacancy_text="", vacancy_title="Рекрутер", paraphrase=paraphrase,
        evidence=facts, today=TODAY, cfg=cfg or lb.BuilderConfig(), rng=random.Random(1), want=want, leaks=leaks, mask=mask)


def _bad(fact, problems):
    return "Вёл поиск — а не просто подбор — на уровне CEO."          # тире: отклонён оба раза


def _paraphrase(fact, problems):
    return _bad(fact, problems) if fact.number == 1 else "Нашёл кандидатов и провёл интервью."


def test_verbatim_replaces_next_line_when_both_paraphrases_rejected():
    cv = STRONG + "\n" + WEAK + "\n"
    letter, report = _run(cv, _paraphrase)
    assert "Закрыл позиции топ-менеджмента для руководителей, директоров, партнёров" in letter
    assert "Нашёл кандидатов" not in letter and report["evidence"] == 1
    first = report["paragraphs"][0]
    assert first["ok"] and first["verbatim"] and first["attempts"] == 2
    assert first["history"][-1][1] == []


def test_long_list_cut_by_code_in_verbatim():
    cv = "Закрывал вакансии разработчиков, аналитиков, дизайнеров, юристов, бухгалтеров, маркетологов, продавцов\n"
    letter, report = _run(cv, _bad)
    assert report["paragraphs"][0]["verbatim"]
    assert "разработчиков, аналитиков, дизайнеров" in letter and "юристов" not in letter


def test_verbatim_failing_company_check_goes_to_next_line():
    cv = STRONG + "\n" + WEAK + "\n"
    letter, report = _run(cv, _paraphrase, leaks=lambda t: ["Acme"] if "директоров" in t else [])
    assert "Нашёл кандидатов" in letter
    first = report["paragraphs"][0]
    assert not first["ok"] and not first["verbatim"] and first["history"][-1][1][0].startswith("дословно: запрещено в письме")


def test_masked_company_in_line_skips_verbatim():
    """Маска заменила название работодателя в строке → дословную не берём (в письме была бы дыра/плейсхолдер), идём к следующей строке."""
    cv = STRONG + "\n" + WEAK + "\n"
    letter, report = _run(cv, _paraphrase, mask=lambda t: t.replace("клиентов", "[компания]"))
    assert "[компания]" not in letter and "Нашёл кандидатов" in letter
    first = report["paragraphs"][0]
    assert not first["ok"] and not first["verbatim_tried"] and first["attempts"] == 2


def test_attempts_count_only_paraphrases():
    letter, report = _run(STRONG + "\n", _bad)
    first = report["paragraphs"][0]
    assert first["verbatim"] and first["verbatim_tried"] and first["attempts"] == 2 and len(first["history"]) == 3


def test_flag_false_keeps_old_behaviour():
    cv = STRONG + "\n" + WEAK + "\n"
    letter, report = _run(cv, _paraphrase, cfg=replace(lb.BuilderConfig(), verbatim_fallback=False))
    assert "Нашёл кандидатов" in letter and "Закрыл позиции" not in letter
    assert report["paragraphs"][0]["attempts"] == 2 and not report["paragraphs"][0]["verbatim"]


def test_verbatim_paragraph_normalizes():
    cfg = lb.BuilderConfig()
    assert lb.verbatim_paragraph("  • вёл найм - в крипто  и сорсинг", cfg) == "Вёл найм, в крипто и сорсинг."
    assert lb.verbatim_paragraph("Один. Два. Три.", cfg) == "Один. Два."
    assert lb.verbatim_paragraph("  - ", cfg) == ""


def test_config_flag_default_true():
    from core.config import LettersBuilderCfg
    assert LettersBuilderCfg().verbatim_fallback is True and lb.BuilderConfig.from_mapping(LettersBuilderCfg().model_dump()).verbatim_fallback is True


def test_label_with_colon_is_not_taken_verbatim():
    """#266 решение 2а: «Метка: текст» дословно не берём — следующая строка."""
    cv = "Executive search по отдельным проектам: CEO, CTO, Treasury со знанием крипторынка"+"\n"+WEAK+"\n"
    letter, report = _run(cv, _paraphrase)
    first = report["paragraphs"][0]
    assert not first["ok"] and first["verbatim_tried"] and first["history"][-1][1] == ["дословно: пусто"]
    assert "Executive search" not in letter and "Нашёл кандидатов" in letter
    assert lb.verbatim_paragraph("Проект: сервис поиска", lb.BuilderConfig()) == ""


def test_judge_failure_does_not_trigger_verbatim(caplog):
    """#266 решение 1а: сбой судьи (None) — дословный ход не применяется, WARN, следующая строка."""
    cv = STRONG + "\n" + WEAK + "\n"
    facts = lb.cv_facts(cv)
    with caplog.at_level("WARNING", logger="jobbot"):
        letter, report = lb.build_letter(
            russian=True, name="Иван", headline="Recruiter", cv_text=cv, vacancy_text="", vacancy_title="Рекрутер",
            paraphrase=lambda f, p: "Нашёл кандидатов и провёл интервью.", evidence=facts, today=TODAY, cfg=lb.BuilderConfig(),
            rng=random.Random(1), want=1, judge=lambda f, t: None)
    assert all(not p["verbatim_tried"] and not p["ok"] for p in report["paragraphs"]) and report["evidence"] == 0
    assert "Закрыл позиции" not in letter and "судья не ответил" in caplog.text

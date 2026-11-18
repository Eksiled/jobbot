"""#266: перефраз строки отклонён все попытки → абзац почти дословно из самой строки CV (флаг `verbatim_fallback`), а не следующая строка."""
import random
from dataclasses import replace
from datetime import date

from core import letter_build as lb

TODAY = date(2026, 11, 18)
STRONG = "закрыл позиции топ-менеджмента: руководителей, директоров, партнёров для крупных клиентов"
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
    assert "Закрыл позиции топ-менеджмента, руководителей, директоров, партнёров" in letter
    assert "Нашёл кандидатов" not in letter and report["evidence"] == 1
    first = report["paragraphs"][0]
    assert first["ok"] and first["verbatim"] and first["attempts"] == 2
    assert first["history"][-1][1] == []


def test_long_list_cut_by_code_in_verbatim():
    cv = "Закрывал вакансии: разработчиков, аналитиков, дизайнеров, юристов, бухгалтеров, маркетологов, продавцов\n"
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
    assert lb.verbatim_paragraph("  • вёл найм - в крипто:  сорсинг", cfg) == "Вёл найм, в крипто, сорсинг."
    assert lb.verbatim_paragraph("Один. Два. Три.", cfg) == "Один. Два."
    assert lb.verbatim_paragraph("  - ", cfg) == ""


def test_config_flag_default_true():
    from core.config import LettersBuilderCfg
    assert LettersBuilderCfg().verbatim_fallback is True and lb.BuilderConfig.from_mapping(LettersBuilderCfg().model_dump()).verbatim_fallback is True


def test_colon_heading_list_is_trimmed_after_normalization():
    """«Заголовок: a, b, c, d» — до замены двоеточия 4 элемента (не режется), после — 5: код режет снова, абзац проходит."""
    cv = "Executive search по отдельным проектам: CEO, CTO, Treasury со знанием крипторынка, регулярная коммуникация с C-level\n"
    letter, report = _run(cv, _bad)
    assert report["paragraphs"][0]["verbatim"] and "Executive search по отдельным проектам, CEO, CTO." in letter

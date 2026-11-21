"""#270: в письме 1 факт → абзац из строки CV целиком (до `single_max_sentences` фраз, перечень не урезается до 3); 2+ фактов — как раньше."""
import random
from dataclasses import replace
from datetime import date

from core import letter_build as lb
from core import letter_gen
from core.config import Config
from core.text_gen import _letters_cfg

TODAY = date(2026, 11, 19)
LONG = "Закрывал вакансии разработчиков, аналитиков, дизайнеров, юристов, бухгалтеров, маркетологов, продавцов. Вёл заказчика от брифа до оффера."
CV = LONG + "\nЗапустил реферальную программу и закрыл по ней вакансии инженеров быстрее обычного.\n"
VAC = "Ищем рекрутера в продуктовую команду. Удалённо. Закрывать технические вакансии."


def _bad(fact, problems):
    return "Вёл поиск — а не просто подбор — на уровне CEO."


def _run(paraphrase, *, single, cfg=None, want=1, cv=LONG + "\n"):
    return lb.build_letter(
        russian=True, name="Иван", headline="Recruiter", cv_text=cv, vacancy_text="", vacancy_title="Рекрутер", paraphrase=paraphrase,
        evidence=lb.cv_facts(cv), today=TODAY, cfg=cfg or lb.BuilderConfig(), rng=random.Random(1), want=want, single=single)


def test_single_verbatim_keeps_full_list_and_two_sentences():
    letter, report = _run(_bad, single=True)
    assert "разработчиков, аналитиков, дизайнеров, юристов, бухгалтеров, маркетологов, продавцов." in letter
    assert "Вёл заказчика от брифа до оффера." in letter and report["single"] and report["paragraphs"][0]["verbatim"]


def test_multi_fact_verbatim_unchanged_list_cut_to_three():
    letter, report = _run(_bad, single=False)
    assert "юристов" not in letter and "разработчиков, аналитиков, дизайнеров" in letter and not report["single"]


def test_single_paraphrase_gets_untrimmed_line_multi_gets_trimmed():
    seen = {}

    def spy(key):
        def paraphrase(fact, problems):
            seen[key] = fact.text
            return "Закрывал вакансии разных специалистов."
        return paraphrase
    _run(spy("single"), single=True)
    _run(spy("multi"), single=False)
    assert "продавцов" in seen["single"] and "продавцов" not in seen["multi"]


def test_single_allows_longer_list_in_paragraph_multi_rejects():
    cfg = lb.BuilderConfig()
    text = "Закрывал вакансии разработчиков, аналитиков, дизайнеров, юристов, бухгалтеров, маркетологов."
    source = ("Закрывал вакансии разработчиков и аналитиков. Искал дизайнеров. "
              "Работал с юристами. Искал бухгалтеров. Подбирал маркетологов.")
    assert lb.check_paragraph(text, source, "", lb.single_fact_cfg(cfg)) == []
    assert any(x.startswith("перечень из") for x in lb.check_paragraph(text, source, "", cfg))


def test_single_limits_come_from_config():
    cfg = replace(lb.BuilderConfig(), single_max_sentences=1, single_max_list_items=3)
    letter, _ = _run(_bad, single=True, cfg=cfg)
    assert "Вёл заказчика" not in letter and "юристов" not in letter
    off = replace(lb.BuilderConfig(), single_whole_line=False)
    letter, report = _run(_bad, single=True, cfg=off)
    assert "юристов" not in letter and not report["single"]


def test_two_facts_do_not_use_single_mode():
    _, report = _run(_bad, single=False, want=2, cv=CV)
    assert not report["single"]


def _call(prompts, score):
    def call(prompt, max_tokens, temperature=0.4):
        if "выбрать из его резюме" in prompt:
            return f'{{"lines": [1, 2], "score": {score}, "adjacent": false, "groups": []}}'
        if "проверяешь один абзац" in prompt:
            return '{"ok": true, "issues": []}'
        prompts.append(prompt)
        return "Закрывал вакансии разных специалистов."
    return call


def _gen(score, length=None):
    prompts = []
    result = letter_gen.generate(
        call=_call(prompts, score), cfg=_letters_cfg(Config()).builder, name="Иван Петров", headline="Recruiter", cv_texts=[CV], vacancy_text=VAC,
        title="Рекрутер", russian=True, manner="", today=TODAY, rng=random.Random(1), mask=lambda t: t, leaks=lambda t: [],
        length=length)
    return result, prompts


def test_generate_single_when_one_fact_from_weak_match():
    result, prompts = _gen(45)
    assert result.report["want"] == 1 and result.report["single"]
    assert "ЦЕЛИКОМ" in prompts[0] and "продавцов" in prompts[0]


def test_generate_not_single_with_two_facts_or_short_manner():
    result, prompts = _gen(65)
    assert result.report["want"] == 2 and not result.report["single"] and "ЦЕЛИКОМ" not in prompts[0]
    result, prompts = _gen(45, length="short")      # одна фраза — выбор человека, не слабый мэтч
    assert result.report["want"] == 1 and not result.report["single"] and "ЦЕЛИКОМ" not in prompts[0]


def test_paraphrase_prompt_modes():
    fact = lb.Fact(1, "Закрывал вакансии")
    assert "ЦЕЛИКОМ" in letter_gen.paraphrase_prompt(fact, True, "", [], (2, 8)) and "до 8" in letter_gen.paraphrase_prompt(fact, True, "", [], (2, 8))
    assert "1–2 КОРОТКИЕ" in letter_gen.paraphrase_prompt(fact, True, "", [])


def test_single_overflow_message_does_not_ask_for_two_three():
    cfg = lb.single_fact_cfg(replace(lb.BuilderConfig(), single_max_list_items=5))
    text = "Закрывал вакансии разработчиков, аналитиков, дизайнеров, юристов, бухгалтеров, маркетологов."
    source = "Закрывал вакансии разработчиков и аналитиков."
    for config in (cfg, lb.BuilderConfig()):
        reasons = lb.check_paragraph(text, source, "", config)
        assert any(r.startswith("перечень из") and "не добавляй" in r and "2–3" not in r for r in reasons)


def test_single_trim_cuts_to_single_limit_not_three():
    line = "Закрывал вакансии разработчиков, аналитиков, дизайнеров, юристов, бухгалтеров, маркетологов, продавцов, водителей, поваров"
    letter, _ = _run(_bad, single=True, cv=line + ".\n")
    assert "водителей" in letter and "поваров" not in letter      # 9 элементов > 8 → остаются первые 8, не 3
    assert lb.BuilderConfig().list_keep == 3 and lb.single_fact_cfg(lb.BuilderConfig()).list_keep == 8


def test_config_raises_single_limits_to_regular_with_warning(caplog):
    cls = _letters_cfg(Config()).builder.__class__
    with caplog.at_level("WARNING"):
        cfg = cls(single_max_list_items=3, single_max_sentences=1)
    assert cfg.single_max_list_items == 4 and cfg.single_max_sentences == 2 and "поднято" in caplog.text
    ok = cls(single_max_list_items=5, single_max_sentences=3)
    assert ok.single_max_list_items == 5 and ok.single_max_sentences == 3


def test_old_config_with_max_list_items_10_starts():
    cls = _letters_cfg(Config()).builder.__class__
    cfg = cls(max_list_items=10)
    assert cfg.single_max_list_items == 10
    assert lb.single_fact_cfg(lb.BuilderConfig.from_mapping(cfg.model_dump())).max_list_items == 10


def test_whole_line_is_not_a_config_key():
    assert lb.BuilderConfig.from_mapping({"whole_line": True}).whole_line is False


def test_report_single_false_when_queue_empty():
    _, report = _run(_bad, single=True, cv="")
    assert report["single"] is False and report["evidence"] == 0

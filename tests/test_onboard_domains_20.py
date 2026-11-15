"""Business-sphere step as buttons (#20, 15.11) and the new `banking` sphere."""

import pytest

from core import onboard_form as form
from core import text_gen
from core.config import Config, Profile
from core.direction import (
    DOMAIN_LABELS,
    DOMAIN_MARKERS,
    DOMAINS,
    classify_domain,
    domain_scores,
    map_target_domains,
)
from core.onboard_form import FIELDS, Refs, apply_answers, field_by_key, question_fields
from core.scoring_v2 import (
    DOMAIN_PATTERNS,
    derived_scoring_raw,
    effective_scoring,
    validate_scoring_v2_split,
)
from core.scoring_v2 import (
    DOMAINS as V2_DOMAINS,
)
from part_onboard import form_state as fs

REFS = Refs()
ITEM = field_by_key("target_domains")
FI = next(i for i, f in enumerate(FIELDS) if f.key == "target_domains")


def draft_at(profile=None, **extra):
    draft = fs.new_draft(profile or {}, [], "llm", [], "cv.txt")
    draft["answers"] = {f.key: None for f in FIELDS if f.key != "target_domains"}
    draft.update(extra)
    fs._ask(draft, "target_domains", REFS, None)
    return draft


def labels(msg):
    return [label for row in msg.rows for label, _ in row]


def press(draft, label_or_code):
    """Press a button of the current view: by exact label (marker included) or by callback code suffix."""
    view = fs.field_view(draft, REFS)
    for row in view.rows:
        for label, data in row:
            if label == label_or_code or label[2:] == label_or_code or data.endswith(f":{label_or_code}"):
                return fs.on_button(draft, data, REFS, None)
    raise AssertionError(f"no button {label_or_code!r} in {labels(view)}")


# ----------------------------- the table of spheres -----------------------------

def test_one_table_of_codes_and_banking_present():
    assert (*DOMAIN_LABELS, "none") == DOMAINS
    assert "none" not in DOMAIN_LABELS and "banking" in DOMAIN_LABELS
    assert len(set(DOMAIN_LABELS.values())) == len(DOMAIN_LABELS)
    assert set(DOMAIN_MARKERS) <= set(DOMAINS)
    assert [o.value for o in ITEM.options()] == list(DOMAIN_LABELS)


# ----------------------------- buttons -----------------------------

def test_step_shows_toggles_other_skip_and_explains_the_question():
    view = fs.field_view(draft_at(), REFS)
    assert "сфере бизнеса работодателя" in view.text and "не технологии" in view.text
    shown = labels(view)
    assert all(f"☐ {label}" in shown for label in DOMAIN_LABELS.values())
    assert {"Далее", fs.LABEL_OTHER, "Пропустить"} <= set(shown)
    assert max(len(row) for row in view.rows) == 2 and len(view.rows) < len(DOMAIN_LABELS)


def test_toggle_then_next_stores_codes():
    draft = draft_at()
    result = press(draft, DOMAIN_LABELS["banking"])
    assert result.edit and result.draft["toggles"] == ["banking"]
    result = press(result.draft, DOMAIN_LABELS["crypto"])
    assert result.draft["toggles"] == ["banking", "crypto"]  # options order
    assert f"✅ {DOMAIN_LABELS['banking']}" in labels(fs.field_view(result.draft, REFS))
    done = press(result.draft, "next")
    assert set(done.draft["answers"]["target_domains"]) == {"banking", "crypto"}
    profile = apply_answers({}, done.draft["answers"])
    assert set(profile["target_domains"]) == {"banking", "crypto"}
    assert map_target_domains(profile["target_domains"])[1] == []


def test_next_without_choice_is_rejected_and_hints_skip():
    result = press(draft_at(), "next")
    assert "target_domains" not in result.draft["answers"]
    assert "Пропустить" in result.messages[0].text and result.draft["attempts"]["target_domains"] == 1


def test_skip_leaves_no_answer():
    result = press(draft_at(), "s")
    assert "target_domains" not in result.draft["answers"]
    assert "target_domains" in result.draft["skipped"] and result.draft["field"] != "target_domains"


def test_other_button_asks_to_type_without_changing_draft():
    draft = draft_at()
    result = press(draft, fs.LABEL_OTHER)
    assert result.changed is False and result.messages[0].text == fs.TEXT_WRITE_OTHER
    assert result.draft["toggles"] == draft["toggles"]


# ----------------------------- «Другое» -----------------------------

def test_typed_recognised_sphere_is_switched_on_and_banking_synonyms_work():
    draft = press(draft_at(), DOMAIN_LABELS["crypto"]).draft
    result = fs.on_text(draft, "финансовый сектор / банкинг", REFS, None)
    assert result.draft["toggles"] == ["banking", "crypto"]
    assert result.messages[0].text == f"Добавил: {DOMAIN_LABELS['banking']}."
    assert f"✅ {DOMAIN_LABELS['banking']}" in labels(result.messages[-1])
    assert "target_domains" not in result.draft["answers"]


def test_typed_unrecognised_is_named_not_stored():
    draft = draft_at()
    result = fs.on_text(draft, "высоконагруженные микросервисные платформы", REFS, None)
    assert result.draft["toggles"] == []
    text = result.messages[0].text
    assert "«высоконагруженные микросервисные платформы» не распознал — в оценке не учитывается" in text
    assert "кнопкой" in text and "Добавил" not in text
    assert "target_domains" not in result.draft["answers"]
    done = press(result.draft, "next")
    assert "target_domains" not in done.draft["answers"]


def test_typed_mixed_recognised_and_not():
    result = fs.on_text(draft_at(), "банки, космические технологии", REFS, None)
    assert result.draft["toggles"] == ["banking"]
    assert "Добавил" in result.messages[0].text and "«космические технологии» не распознал" in result.messages[0].text


def test_typed_empty_or_link_is_rejected():
    result = fs.on_text(draft_at(), "   ", REFS, None)
    assert result.draft["attempts"]["target_domains"] == 1


# ----------------------------- CV prefill, fix from summary -----------------------------

def test_cv_free_text_is_mapped_for_prefill_and_asked_unless_fully_recognised():
    assert field_by_key("target_domains").read({"target_domains": ["финтех", "IT"]}) == ["fintech"]
    assert ITEM in question_fields({"target_domains": ["финтех", "IT"]})      # «IT» not recognised → ask
    assert ITEM in question_fields({"target_domains": ["IT"]})
    assert ITEM not in question_fields({"target_domains": ["финтех", "banking"]})
    draft = draft_at({"target_domains": ["финтех", "IT"]})
    assert draft["toggles"] == ["fintech"]
    assert f"✅ {DOMAIN_LABELS['fintech']}" in labels(fs.field_view(draft, REFS))


def test_fix_from_summary_uses_same_screen_and_returns_to_summary():
    draft = draft_at({"target_domains": ["fintech"]})
    draft.update(return_to_summary=True)
    pressed = press(draft, DOMAIN_LABELS["banking"])
    done = press(pressed.draft, "next")
    assert set(done.draft["answers"]["target_domains"]) == {"fintech", "banking"}
    assert done.draft["step"] == fs.STEP_SUMMARY
    assert DOMAIN_LABELS["banking"] in done.messages[-1].text


def test_toggles_validated_in_draft():
    draft = draft_at()
    draft["toggles"] = ["banking"]
    assert fs.check_draft(draft) is draft
    draft["toggles"] = ["не такая сфера"]
    assert fs.check_draft(draft) is None


# ----------------------------- banking: synonyms and markers -----------------------------

@pytest.mark.parametrize("value", [
    "банк", "Банки", "банкинг", "банковский сектор", "финансовый сектор", "финансового сектора", "финсектор",
    "banking", "Bank", "banks", "financial sector", "Финтех / банки"])
def test_banking_synonyms(value):
    assert "banking" in map_target_domains([value])[0]


@pytest.mark.parametrize("value", ["банкет", "банкрот", "bankruptcy", "финансист", "банкомат"])
def test_banking_synonym_whole_word_no_false_hits(value):
    assert "banking" not in map_target_domains([value])[0]


def test_domain_code_maps_to_itself():
    assert map_target_domains(["ai_ml", "b2b_saas", "banking"]) == (["ai_ml", "b2b_saas", "banking"], [])


@pytest.mark.parametrize("text", [
    "Retail banking sector, we are hiring a recruiter", "Работа в банковском секторе, ищем рекрутера",
    "Коммерческий банк ищет рекрутера", "Investment bank: HR business partner"])
def test_banking_markers_hit(text):
    assert domain_scores([text])["banking"] == 1


@pytest.mark.parametrize("text", [
    "Оплата банковской картой, принимаем переводы", "Выплата через банк, банковский перевод по договору",
    "Платёжная система: эквайринг и банк-партнёр", "Bank transfer or crypto payment, we hire", "Neobank hiring",
    "Работаем с банками-партнёрами", "Банкет для команды", "Банковская карта Visa"])
def test_banking_markers_no_false_positives(text):
    assert domain_scores([text])["banking"] == 0


def test_classify_domain_banking():
    posts = ["Коммерческий банк ищет рекрутера", "В банковском секторе открыта вакансия HR"]
    assert classify_domain(posts) == "banking"
    assert classify_domain(["Оплата банковской картой", "банковский перевод"]) == "none"


# ----------------------------- v2 consumers -----------------------------

def test_v2_taxonomy_presets_and_enum_include_banking():
    assert "banking" in V2_DOMAINS
    assert validate_scoring_v2_split(Config(), {})[0] == []
    presets = Config().scoring_v2.presets
    assert presets["hr"]["scales"]["domain"]["banking"] == 0.5
    assert presets["neutral"]["scales"]["domain"]["banking"] == 0.5
    assert "banking" in text_gen.MATCH_FACTS_ENUMS["domain"]
    assert "banking" in text_gen.EXTRACT_FACTS_PROMPT.split('"domain": "')[1].split('"')[0].split("|")
    assert "banking" not in presets["hr"]["scales"]["startup_risk_domains"]


def test_v2_banking_tier_from_stored_codes_and_old_phrases():
    for domains in (["banking"], ["банки"], ["финансовый сектор"]):
        profile = Profile(direction="engineering", target_domains=domains)
        assert derived_scoring_raw(profile)["domain_tiers"] == {"banking": 1.0}, domains
    assert effective_scoring(Profile(direction="engineering", target_domains=["fintech", "banking"])
                             ).domain_tiers == {"fintech": 1, "banking": 1}
    assert "banking" in DOMAIN_PATTERNS and "банк" not in DOMAIN_PATTERNS["fintech"]


# ----------------------------- second pass (review fixes) -----------------------------

def test_two_columns_only_for_the_sphere_step():
    wide = [(f"Длинная подпись кнопки {i}", f"d{i}") for i in range(10)]
    assert max(len(r) for r in fs._chunk(wide)) == 1          # other screens as before
    assert max(len(r) for r in fs._chunk(wide, two_columns=True)) == 2
    fix_rows = fs.fix_pick_view(draft_at()).rows
    assert max(len(r) for r in fix_rows[:-1]) <= 2 and all(len(r) == 1 for r in fix_rows if len(r[0][0]) > 16)


def test_prompt_shows_sphere_labels_not_codes():
    profile = Profile(target_domains=["banking", "ai_ml", "своя сфера"])
    names = text_gen._domain_names(profile.target_domains)
    assert names == f"{DOMAIN_LABELS['banking']}, {DOMAIN_LABELS['ai_ml']}, своя сфера"


@pytest.mark.parametrize("value", ["bankruptcy", "банкрот", "банкет", "банкомат"])
def test_v2_banking_pattern_no_false_hits(value):
    import re
    assert not re.search(DOMAIN_PATTERNS["banking"], value, re.IGNORECASE)
    assert derived_scoring_raw(Profile(direction="engineering", target_domains=[value])).get("domain_tiers") is None


@pytest.mark.parametrize("value", ["bank", "banks", "banking", "банк", "банки", "банков", "банковский сектор"])
def test_v2_banking_pattern_hits(value):
    tiers = derived_scoring_raw(Profile(direction="engineering", target_domains=[value]))["domain_tiers"]
    assert tiers == {"banking": 1.0}


def test_skip_names_unrecognised_cv_spheres():
    draft = draft_at({"target_domains": ["финтех", "высоконагруженные платформы"]})
    result = press(draft, "s")
    assert "«высоконагруженные платформы»" in result.messages[0].text
    assert "не учитываются" in result.messages[0].text and "финтех" not in result.messages[0].text
    assert "target_domains" not in result.draft["answers"]
    clean = press(draft_at({"target_domains": ["финтех"]}), "s")
    assert "не распознал" not in clean.messages[0].text


def test_existing_owner_profile_is_not_incomplete_and_not_reasked():
    owner = {"target_domains": ["крипта", "финтех", "IT", "продуктовые IT-компании"]}
    assert "target_domains" not in form.missing_fields(owner)
    assert ITEM.required is False
    assert form.unrecognised_domains(owner) == ["IT", "продуктовые IT-компании"]
    assert ITEM.read(owner) == ["crypto", "fintech"]
    # the fresh questionnaire would ask again, but only `question_fields` of a NEW draft uses `ask_if`
    assert ITEM in question_fields(owner)


def test_old_skip_callback_still_skips_draft_without_toggles():
    draft = fs.new_draft({}, [], "llm", [], "cv.txt")
    draft["answers"] = {f.key: None for f in FIELDS if f.key != "target_domains"}
    draft.update(step=fs.STEP_FIELD, field="target_domains")        # draft saved before the buttons existed
    assert fs.check_draft(draft) is draft
    result = fs.on_button(draft, f"oform:x:{FI}:s", REFS, None)
    assert "target_domains" in result.draft["skipped"] and not result.stale
    pressed = fs.on_button(draft, f"oform:o:{FI}:{list(DOMAIN_LABELS).index('banking')}", REFS, None)
    assert pressed.draft["toggles"] == ["banking"]

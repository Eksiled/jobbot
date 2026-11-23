"""#291: точное имя для писем из анкеты вместо обязательного разбора ФИО."""
import random
from datetime import date

from core import letter_build as lb
from core import letter_gen, onboard_form, text_gen
from core.config import LettersCfg, Profile
from part_onboard import phrase_offer_flow


def test_letter_name_fields_override_ambiguous_full_name_by_language():
    profile = Profile(name="Кузнецов Олег", letter_name_ru="Олег", letter_name_en="Oleg")
    assert lb.letter_name(profile, russian=True) == "Олег"
    assert lb.letter_name(profile, russian=False) == "Oleg"


def test_empty_letter_name_fields_keep_legacy_fallback():
    profile = Profile(name="Кузнецов Олег Андреевич", letter_name_ru=" ", letter_name_en="")
    assert lb.letter_name(profile, russian=True) == "Олег"
    assert lb.letter_name(profile, russian=False) == "Oleg"


def test_generate_preserves_exact_multiword_letter_name():
    result = letter_gen.generate(
        call=lambda prompt, max_tokens, temperature: "",
        cfg=LettersCfg().builder,
        name="Smith Mary Jane",
        preferred_name="Mary Jane",
        headline="Recruiter",
        cv_texts=[],
        vacancy_text="Recruiter",
        title="Recruiter",
        russian=False,
        manner="",
        today=date(2026, 11, 23),
        rng=random.Random(1),
        mask=lambda text: text,
        leaks=lambda text: [],
    )
    assert "Mary Jane" in result.report["intro"]


def test_textgen_passes_profile_letter_name_to_generator(monkeypatch):
    captured = {}

    def fake_generate(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(text_gen.letter_gen, "generate", fake_generate)
    generator = text_gen.TextGen.__new__(text_gen.TextGen)
    generator._voice = lambda: {}
    generator.generation_model = "test"
    profile = Profile(name="Кузнецов Олег", letter_name_ru="Олег", letter_name_en="Oleg")
    generator._letter("Вакансия рекрутёра", profile, title="Recruiter", cv_texts=[], extras=[], title_from_post=False, cfg=None)
    assert captured["preferred_name"] == "Олег"


def test_letter_name_fields_are_optional_and_saved_by_form():
    for key, value in (("letter_name_ru", "Олег"), ("letter_name_en", "Oleg")):
        field = onboard_form.field_by_key(key)
        assert not field.required
        assert onboard_form.BUTTON_SKIP in [button.value for button in field.extra_buttons]
        assert field.parse(f"  {value}  ", None, None) == value
        assert onboard_form.apply_answers({}, {key: value})[key] == value
        assert getattr(Profile(**{key: value}), key) == value
    assert isinstance(onboard_form.field_by_key("letter_name_ru").parse("Олег: QA", None, None), onboard_form.Reject)


def test_intro_wording_edit_is_not_fact_edit_with_explicit_letter_name():
    profile = Profile(name="Кузнецов Олег", headline="Recruiter", letter_name_ru="Олег")
    draft = "Здравствуйте!\n\nМеня зовут Олег, я Recruiter. Откликаюсь на «QA Lead».\n\nФакт."
    final = "Здравствуйте!\n\nЯ Олег, Recruiter. Откликаюсь на «QA Lead».\n\nФакт."
    edits, facts_edit = phrase_offer_flow.plan(draft, final, profile, {}, lb.BuilderConfig())
    assert not facts_edit
    assert [edit.kind for edit in edits] == ["intro"]

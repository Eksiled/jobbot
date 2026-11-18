"""#262 (прототип): судья смысла по трём классам (14в), мок нейросети."""
import json
import random
from datetime import date

from core import letter_build as lb
from core import letter_gen
from scripts import smoke_262 as proto

TODAY = date(2026, 11, 18)


def test_parse_judge_classes():
    reply = json.dumps({"ok": False, "issues": [{"class": 2, "text": "вёл вместо координировал"}, {"class": 3, "text": "чужая сторона"},
                                                 {"class": 1, "text": "новый домен"}]})
    assert lb.parse_judge(reply) == ["класс 2 (завышение роли): вёл вместо координировал", "класс 3 (подмена смысла): чужая сторона",
                                     "класс 1 (новый факт): новый домен"]
    assert lb.parse_judge('{"ok": true, "issues": []}') == []
    assert lb.parse_judge('{"ok": false, "issues": [{"class": 9, "text": "x"}]}') == []          # не один из трёх классов — не отказ
    assert lb.parse_judge('{"ok": false, "issues": [{"class": 1}]}') == ["класс 1 (новый факт): расхождение не названо"]
    assert lb.parse_judge("[1, 2]") is None and lb.parse_judge("мусор") is None


def test_judge_prompt_has_three_classes_examples_and_allowed_synonyms():
    prompt = letter_gen.judge_prompt("строка", "абзац")
    for needle in ("НОВЫЙ ФАКТ", "ЗАВЫШЕНИЕ", "ПОДМЕНА", "координировал", "со стороны соискателя", "closed the trading segment",
                   "внедрил / сделал / занимался / запустил", '"class"'):
        assert needle in prompt
    assert "ИСХОДНАЯ СТРОКА РЕЗЮМЕ: строка" in prompt and "АБЗАЦ ПИСЬМА: абзац" in prompt


class _FakeCall:
    """Нейросеть-мок: судья отклоняет всё, кроме контролей (ожидание — как у настоящего)."""

    def __init__(self):
        self.prompts = []

    def __call__(self, prompt, max_tokens, temperature=0.4):
        self.prompts.append((max_tokens, temperature))
        controls = any(c[2] in prompt for c in proto.JUDGE_REGRESSIONS if c[3])
        if controls:
            return '{"ok": true, "issues": []}'
        return '{"ok": false, "issues": [{"class": 3, "text": "подмена"}]}'


def test_regression_set_covers_owner_cases_and_runs_with_mock():
    labels = [r[0] for r in proto.JUDGE_REGRESSIONS]
    assert sum("класс 3" in x for x in labels) == 4 and sum("класс 2" in x for x in labels) == 2 and sum("класс 1" in x for x in labels) == 1
    assert sum(1 for r in proto.JUDGE_REGRESSIONS if r[3]) == 2            # два контроля: «Сделал AI-агента» и верный пересказ
    fake = _FakeCall()
    out = proto.run_regressions(fake)
    assert len(out) == len(proto.JUDGE_REGRESSIONS) and all(good for _label, good, _v in out)
    assert all(t == 0.0 for _m, t in fake.prompts)                         # температура 0, один вызов на случай


def test_judge_class_goes_into_retry_instruction_and_rejection_is_per_class():
    cv = "Координировал delivery кросс-функциональной команды разработчиков и тестировщиков."
    fact = lb.Fact(1, cv)
    seen = []

    def paraphrase(f, problems):
        seen.append(list(problems))
        return "Вёл команду разработчиков и тестировщиков." if not problems else "Координировал команду разработчиков и тестировщиков."

    verdicts = iter([["класс 2 (завышение роли): вёл вместо координировал"], []])
    letter, report = lb.build_letter(
        russian=True, name="Иван", headline="Recruiter", cv_text=cv, vacancy_text="", vacancy_title="Рекрутер", paraphrase=paraphrase,
        evidence=[fact], today=TODAY, cfg=lb.BuilderConfig(), rng=random.Random(1), judge=lambda f, t: next(verdicts))
    assert seen[1] == ["смысл: класс 2 (завышение роли): вёл вместо координировал"]
    assert report["paragraphs"][0]["ok"] and "Координировал команду" in letter and "Вёл команду" not in letter


def test_live_skips_vacancies_with_profile_missing_in_install():
    items = [{"n": 1, "profile": "lead"}, {"n": 2, "profile": "other"}, {"n": 3, "profile": "lead"}]
    kept, skipped = proto.split_by_profiles(items, {"lead": object()})
    assert [i["n"] for i in kept] == [1, 3]
    assert skipped == ["пропущено: профиля other нет в установке (вакансия №2)"]
    kept, skipped = proto.split_by_profiles(items[1:2], {"lead": object()})
    assert kept == [] and len(skipped) == 1

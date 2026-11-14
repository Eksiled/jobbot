"""#158: forbidden words (role_exclude, stop words) under negation are not a reject."""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.config import NegationCfg, TgFilterCfg
from core.text_match import first_forbidden, forbidden_hit, match_negated
from part_tg_monitor.filtering import keyword_match, profile_keyword_gate

RULES = NegationCfg()
ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("text, word", [
    ("Рекрутер, без массового подбора", "массов"),
    ("Рекрутер. Массовый подбор не нужен", "массов"),
    ("Массового подбора нет, только IT", "массов"),
    ("Никаких холодных звонков", "холодн"),
    ("Recruiter, no high-volume", "high-volume"),
    ("Recruiter without cold calling", "cold calling"),
    ("Cold calling not required", "cold calling"),
    ("Не нужен массовый подбор", "массов"),                 # решение «Га»: маркер «до» целиком
    ("Не требуется холодных звонков", "холодн"),
    ("Холодные звонки не нужны", "холодн"),                 # однословный элемент: окно «после» = 1
    ("Массовый подбор не нужен", "массов"),                 # после — в той же именной группе
    ("Это не массовый найм", "массов"),
    ("Non-sales recruiter role", "sales"),
])
def test_negated_forbidden_word_is_not_a_hit(text, word):
    assert not forbidden_hit(text, word, RULES)


@pytest.mark.parametrize("text, word", [
    ("Рекрутер массового подбора", "массов"),
    ("Не только массовый подбор, но и IT", "массов"),       # «не только» — не отрицание
    ("Без опыта массового подбора не берём", "массов"),     # «без опыта» — не отрицание
    ("Опыт не менее года массового подбора", "массов"),
    ("Без опыта, массовый подбор", "массов"),               # отрицание в соседней части
    ("Офис не нужен; массовый подбор", "массов"),
    ("Удалёнка — не обсуждается — массовый подбор", "массов"),
    ("Not only high-volume hiring", "high-volume"),
    # решение владельца 14.11 «3б»: «до» — только вплотную, «после» — в той же именной группе
    ("Не боишься холодных звонков?", "холодн"),
    ("Без всякого массового подбора", "массов"),
    ("Массовый подбор опыт не нужен", "массов"),
    ("High-volume hiring experience not required", "high-volume"),
    # решение «Да»: у фразы окно «после» = 0
    ("Mass hiring experience not required", "mass hiring"),
    ("Cold calling is not required", "cold calling"),
])
def test_non_negated_forbidden_word_stays_a_hit(text, word):
    assert forbidden_hit(text, word, RULES)


def test_match_is_by_word_boundary_and_cases():
    assert forbidden_hit("Массовому подбору — да", "массов", RULES)
    assert not forbidden_hit("Amass data", "mass", RULES)   # слово внутри другого — не матч
    assert forbidden_hit("Ищу работу #резюме", "#резюме", RULES)
    assert not forbidden_hit("Ищу работу резюме", "#резюме", RULES)
    assert not forbidden_hit("Не #резюме, а вакансия", "#резюме", RULES)


def test_any_non_negated_occurrence_is_a_hit():
    assert forbidden_hit("Без массового подбора. Массовый подбор в пике", "массов", RULES)


def test_marker_is_a_whole_word_not_a_prefix():
    # «не» не ловит «необходим», «нет» не ловит «нетворкинг».
    assert forbidden_hit("Необходим массовый подбор", "массов", RULES)


def test_gap_words_are_configurable():
    wide = NegationCfg(before_gap_words=1, after_gap_words=2)
    assert not forbidden_hit("без всякого массового подбора", "массов", wide)
    assert forbidden_hit("без всякого массового подбора", "массов", RULES)
    assert not forbidden_hit("Массовый подбор опыт не нужен", "массов", wide)
    assert forbidden_hit("Холодные звонки не нужны", "холодн", NegationCfg(after=[]))


def test_markers_come_from_config_not_logic():
    custom = NegationCfg(before=["ohne"], after=[], exceptions=[])
    assert not forbidden_hit("Recruiter ohne cold calling", "cold calling", custom)
    assert forbidden_hit("Recruiter without cold calling", "cold calling", custom)


def test_match_negated_offsets():
    text = "без массового подбора"
    start = text.index("массового")
    assert match_negated(text, start, start + len("массового"), RULES)


def test_clause_bounds_with_several_breaks():
    text = "Офис; без массового подбора, холодные звонки — не нужны. Массовый подбор не нужен"
    assert not forbidden_hit(text, "массов", RULES)
    assert forbidden_hit(text, "холодн", RULES)               # «— не нужны» в соседней части
    start = text.index("массового")
    assert match_negated(text, start, start + len("массового"), RULES)


def test_first_forbidden_returns_first_real_hit():
    assert first_forbidden("без массового подбора, холодные звонки", ["массов", "холодн"], RULES) == "холодн"
    assert first_forbidden("", ["массов"], RULES) is None
    assert first_forbidden("массовый", ["", "  "], RULES) is None


PROFILE = SimpleNamespace(filter_keywords=["рекрут"], role_exclude=["массов"])


def test_profile_gate_role_exclude_under_negation_passes():
    gate = profile_keyword_gate("Рекрутер без массового подбора", {"hr": PROFILE}, [], RULES)
    assert gate.passed and not gate.excluded


def test_profile_gate_role_exclude_still_rejects():
    gate = profile_keyword_gate("Рекрутер, не только массовый подбор", {"hr": PROFILE}, [], RULES)
    assert not gate.passed and gate.reason == "role_exclude: массов"


def test_stop_words_respect_negation_in_gate_and_keyword_match():
    gate = profile_keyword_gate("Рекрутер, без вебинаров", {"hr": PROFILE}, ["вебинар"], RULES)
    assert gate.passed and not gate.stop_word
    assert keyword_match("Рекрутер: вебинар", ["рекрут"], ["вебинар"], RULES)[0] == "reject"
    assert keyword_match("Рекрутер, без вебинаров", ["рекрут"], ["вебинар"], RULES)[0] == "pass"


def test_tg_filter_cfg_carries_negation_rules():
    assert isinstance(TgFilterCfg().negation, NegationCfg)
    assert TgFilterCfg(negation={"before": ["ohne"]}).negation.before == ["ohne"]


GATE_FUNCS = {"profile_keyword_gate": 3, "keyword_match": 3, "gate_eligible_profiles": 3}
GATE_MODULE = "part_tg_monitor.filtering"


def _gate_calls_without_negation(tree: ast.Module, *, defining: bool = False) -> list[int]:
    """Lines of gate calls that pass no negation rules. Resolves imports: `from filtering
    import f as g` and `import ...filtering as m` / `from part_tg_monitor import filtering`;
    a same-named method of another object is not a gate call."""
    names = {name: name for name in GATE_FUNCS} if defining else {}
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module == GATE_MODULE or (node.level and node.module == "filtering")):
            names.update({a.asname or a.name: a.name for a in node.names if a.name in GATE_FUNCS})
        elif isinstance(node, ast.ImportFrom) and node.module == "part_tg_monitor":
            modules.update(a.asname or a.name for a in node.names if a.name == "filtering")
        elif isinstance(node, ast.Import):
            modules.update(a.asname for a in node.names if a.name == GATE_MODULE and a.asname)
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            real = names.get(func.id)
        elif (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
              and func.value.id in modules):
            real = func.attr if func.attr in GATE_FUNCS else None
        else:
            real = None
        if real and len(node.args) <= GATE_FUNCS[real] and not any(k.arg == "negation" for k in node.keywords):
            lines.append(node.lineno)
    return lines


def test_gate_call_guard_resolves_aliases_and_ignores_foreign_methods():
    src = """
from part_tg_monitor.filtering import profile_keyword_gate as gate
from part_tg_monitor import filtering as flt
gate(t, p, s)
flt.keyword_match(t, k, s)
gate(t, p, s, rules)
other.keyword_match(t, k)
keyword_match(t, k, s)
"""
    assert _gate_calls_without_negation(ast.parse(src)) == [4, 5]
    relative = "from .filtering import keyword_match as km\nkm(t, k, s)"
    assert _gate_calls_without_negation(ast.parse(relative)) == [2]


def test_negation_rules_are_required():
    with pytest.raises(TypeError):
        profile_keyword_gate("Рекрутер", {"hr": PROFILE}, [])
    with pytest.raises(TypeError):
        keyword_match("Рекрутер", ["рекрут"], [])


def test_every_gate_call_site_passes_configured_negation():
    """#158 п.1: each production call passes the negation rules (4th positional or negation=)."""
    missing = []
    paths = [*ROOT.glob("core/*.py"), *ROOT.glob("part_*/**/*.py"), *ROOT.glob("scripts/*.py"), ROOT / "main.py"]
    defining = ROOT / "part_tg_monitor" / "filtering.py"
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        missing += [f"{path.relative_to(ROOT)}:{line}"
                    for line in _gate_calls_without_negation(tree, defining=path == defining)]
    assert not missing, missing


def test_manual_apply_profiles_uses_configured_negation():
    from part_hh import runner
    profile = SimpleNamespace(filter_keywords=["рекрут"], role_exclude=["массов"])
    other = SimpleNamespace(filter_keywords=["zzz"], role_exclude=[])
    ohne = NegationCfg(before=["ohne"], after=[], exceptions=[])
    ctx = SimpleNamespace(app=SimpleNamespace(profile=profile, profiles={"hr": profile, "other": other},
                                              cfg=SimpleNamespace(tg_monitor=SimpleNamespace(
                                                  filter=SimpleNamespace(negation=ohne)))))
    # configured «ohne» negates -> HH text passes for «hr»; with the default rules it would be a
    # role_exclude hit and fall through to «all profiles» ({"hr", "other"}).
    got = runner._manual_apply_profiles(ctx, "Рекрутер ohne массового подбора", "", "-")
    assert set(got) == {"hr"}
    ctx.app.cfg.tg_monitor.filter.negation = NegationCfg()
    got = runner._manual_apply_profiles(ctx, "Рекрутер без массового подбора", "", "-")
    assert set(got) == {"hr"}


def _calls(path: str) -> set[str]:
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    return {node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            for node in ast.walk(tree) if isinstance(node, ast.Call)}


def test_every_source_matches_forbidden_words_via_shared_function():
    # TG gate + discovery generic gate (filtering), HH stop words + profile gate (runner).
    assert "first_forbidden" in _calls("part_tg_monitor/filtering.py")
    hh = _calls("part_hh/runner.py")
    assert {"first_forbidden", "profile_keyword_gate"} <= hh
    src = (ROOT / "part_hh/runner.py").read_text(encoding="utf-8")
    assert "sw.lower() in" not in src
    flt = (ROOT / "part_tg_monitor/filtering.py").read_text(encoding="utf-8")
    assert "sw.lower() in" not in flt
    assert "_kw_hit(text_for_kw, w)" not in flt
    # Habr and LinkedIn apply no forbidden-word lists at all (nothing to route).
    for part in ("part_habr", "part_linkedin"):
        for path in (ROOT / part).glob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert "role_exclude" not in text and "stop_words" not in text, path

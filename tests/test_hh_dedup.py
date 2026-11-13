from datetime import UTC, datetime, timedelta

from core.config import Profile
from core.db import DB
from core.hh_dedup import dedup_roles, hh_canonical_key

# Роли профилей кандидата (target_roles / adjacent_roles): IT-квалификатор снимается
# только у тайтлов с этими ролями (#148 п.4, без хардкода HR-ролей).
ROLES = ("Рекрутер", "Recruiter", "HR BP", "HR менеджер", "People Partner", "HRBP", "HRD", "HRM",
         "HRG", "Персонал")


def test_canonical_key_normalizes_whitespace_case_and_legal_form():
    assert hh_canonical_key("ООО\xa0СтарСити", " РЕКРУТЕР\tфрилансер ") == (
        hh_canonical_key("старсити", "рекрутер фрилансер")
    )
    for form in ("ооо", "оао", "зао", "пао", "ао", "ип", "нко", "ано"):
        assert hh_canonical_key(form + " X", "HR") == hh_canonical_key("x", "hr")
    assert hh_canonical_key("ипотека", "HR") != hh_canonical_key("отека", "HR")
    assert hh_canonical_key("X", "HR") != hh_canonical_key("X", "Recruiter")


def test_canonical_delivery_window_and_replace(tmp_path):
    db = DB(tmp_path / "db.sqlite")
    try:
        key = hh_canonical_key("Company", "IT Recruiter")
        db.mark_hh_canonical_delivered(key)
        assert db.hh_canonical_seen(key, 14)
        assert not db.hh_canonical_seen(hh_canonical_key("Company", "Director"), 14)
        old = (datetime.now(UTC) - timedelta(days=15)).isoformat()
        db.conn.execute("UPDATE hh_canonical_delivered SET delivered_at=? WHERE key=?", (old, key))
        db.conn.commit()
        assert not db.hh_canonical_seen(key, 14)
        db.mark_hh_canonical_delivered(key)
        assert db.hh_canonical_seen(key, 14)
    finally:
        db.close()


def test_title_variants_match():
    def key(title):
        return hh_canonical_key("Доксинбокс", title, ROLES)

    assert len({key(title) for title in (
        "IT-рекрутер", "Рекрутер", "Рекрутер полного цикла", "ИТ-рекрутер",
        "айти-рекрутер", "IT рекрутер", "ит рекрутер", "айти рекрутер",
        "Рекрутер full-cycle", "Рекрутер full cycle", "Рекрутер fullcycle",
        "Рекрутер удаленно", "Рекрутер удалёнка", "Рекрутер удаленка",
        "Рекрутер remote", "Рекрутер (удалённо)",
    )}) == 1
    assert key("HR-менеджер") == key("HR менеджер")
    assert key("Рекрутер / HR менеджер (без поиска)") == key(
        "Рекрутер / HR менеджер( без поиска)"
    )


def test_significant_title_and_company_differences_remain():
    pairs = (
        ("HR BP/HR-Business Partner", "Рекрутер"),
        ("Младший менеджер по подбору персонала", "Менеджер по подбору персонала"),
        ("Ведущий специалист по подбору персонала", "Специалист по подбору персонала"),
        ("Senior Recruiter", "Recruiter"),
        ("Рекрутер-фрилансер (Массовый подбор)",
         "Рекрутер-фрилансер (линейный подбор персонала)"),
    )
    for first, second in pairs:
        assert hh_canonical_key("X", first) != hh_canonical_key("X", second)
    assert hh_canonical_key("X", "Рекрутер") != hh_canonical_key("Y", "Рекрутер")


def test_title_boundaries_and_fallback():
    for title in ("Критик", "Recruiter Italy", "itr", "аит", "it"):
        assert hh_canonical_key("X", title) == "x|" + title.lower()
    for title in ("remote", "удалённо", "full-cycle", "()"):
        key = hh_canonical_key("X", title)
        assert key == "x|" + title.lower()


def test_it_markers_are_removed_only_for_profile_roles():
    def key(title):
        return hh_canonical_key("X", title, ROLES)

    for marker in ("IT", "ИТ", "айти"):
        for title in (f"{marker}-рекрутер", f"{marker} рекрутер",
                      f"Рекрутер {marker}", f"Рекрутер ({marker})"):
            assert key(title) == key("Рекрутер")
        assert key(f"{marker}-директор") != key("Директор")
        assert key(f"{marker} Director") != key("Director")
        assert key(f"Director {marker}") != key("Director")
        assert key(f"Director ({marker})") != key("Director")
    assert key("IT Recruiter") == key("Recruiter IT") == key("Recruiter")
    assert key("Head of IT") == "x|head of it"
    assert key("IT precruiter") != key("precruiter")
    assert key("IT charity") != key("charity")
    assert key("IT персональный ассистент") != key("персональный ассистент")
    assert key("IT peoplecounter engineer") != key("peoplecounter engineer")
    assert key("IT HR BP") == key("HR BP")
    assert key("IT-рекрутер") == key("Рекрутер")
    assert key("IT персонал") == key("персонал")
    # роль матчится по границе слова целиком: склонение/другое слово — не роль
    assert key("IT персонала") != key("персонала")
    for role in ("people partner", "hrbp", "hrd", "hrm", "hrg"):
        assert key(f"IT {role}") == key(role)


def test_it_markers_inside_hr_titles_preserve_grade_and_word_boundaries():
    def key(title):
        return hh_canonical_key("X", title, ROLES)

    for marker in ("IT", "ИТ", "айти"):
        assert key(f"Ведущий {marker}-рекрутер") == key("Ведущий рекрутер")
        assert key(f"Senior {marker} Recruiter") == key("Senior Recruiter")
    assert key("Senior IT Recruiter") != key("Recruiter")
    for title in ("Рекрутер в IT", "Рекрутер в ИТ", "Recruiter in IT"):
        assert key(title) == key("Recruiter" if title.startswith("Recruiter") else "Рекрутер")
    assert key("Recruiter in IT, remote") == key("Recruiter")
    assert key("Recruiter in IT!") == key("Recruiter")
    assert key("Критик") == "x|критик"
    assert key("Recruiter Italy") == "x|recruiter italy"
    assert key("IT-директор") != key("Директор")
    assert key("Head of IT") == "x|head of it"


def test_remote_is_removed_only_as_a_qualifier():
    def key(title):
        return hh_canonical_key("X", title)

    assert key("Remote Sensing Engineer") != key("Sensing Engineer")
    assert key("Recruiter (remote)") == key("Recruiter")
    assert key("Recruiter (remote, full cycle)") == key("Recruiter")
    assert key("Рекрутер, удалённо") == key("Рекрутер")
    assert key("Рекрутер (удалённо)") == key("Рекрутер")
    assert key("Remote, Recruiter") == key("Recruiter")
    assert key("Remote – Recruiter") == key("Recruiter")
    assert key("Recruiter (– remote –)") == key("Recruiter")
    assert key("Recruiter (remote sensing)") != key("Recruiter (sensing)")


def test_it_markers_without_profile_roles_are_kept():
    # без ролей профилей IT-квалификатор не снимается ни у кого (никакого HR-фолбэка)
    for title in ("IT Recruiter", "Recruiter (IT)", "IT-Recruiter", "Recruiter в IT"):
        assert hh_canonical_key("X", title) != hh_canonical_key("X", "Recruiter")


def test_it_markers_follow_any_profile_role():
    roles = ("Recruiter",)
    variants = {hh_canonical_key("X", t, roles)
                for t in ("IT Recruiter", "Recruiter (IT)", "IT-Recruiter", "Recruiter в IT", "Recruiter")}
    assert len(variants) == 1
    assert hh_canonical_key("X", "IT-директор", roles) != hh_canonical_key("X", "Директор", roles)
    # «Директор» — роль профиля: схлопывается
    assert hh_canonical_key("X", "IT-директор", ("Директор",)) == hh_canonical_key("X", "Директор", ("Директор",))
    # роль с IT-квалификатором в профиле тоже работает
    assert hh_canonical_key("X", "Recruiter (IT)", ("IT Recruiter",)) == hh_canonical_key("X", "Recruiter")
    # не-HR профиль: Product Manager
    pm = ("Product Manager",)
    assert hh_canonical_key("X", "IT Product Manager", pm) == hh_canonical_key("X", "Product Manager", pm)
    assert hh_canonical_key("X", "IT Recruiter", pm) != hh_canonical_key("X", "Recruiter", pm)


def test_dedup_roles_collects_target_and_adjacent_roles():
    a = Profile(target_roles=["Recruiter", "Talent Acquisition Lead"],
                scoring={"adjacent_roles": [{"name": "HRBP", "pct": 50}]})
    b = Profile(target_roles=["recruiter", "Product Manager"])
    assert dedup_roles({"a": a, "b": b, "none": None}) == (
        "Recruiter", "Talent Acquisition Lead", "HRBP", "Product Manager")
    assert dedup_roles({}) == ()

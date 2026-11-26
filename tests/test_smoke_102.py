from core.config import Config, Profile
from core.db import DB
from scripts.smoke_102 import check_102
from scripts.smoke_live_checks import Install


def test_smoke_102_offline(tmp_path, monkeypatch):
    monkeypatch.delenv('JOBBOT_SMOKE_ATS', raising=False)
    data = tmp_path / 'data'
    data.mkdir()
    db = DB(data / 'db.sqlite')
    db.close()
    profile = Profile(filter_keywords=['engineer'], target_roles=['Engineer'])
    results = check_102(Install(tmp_path, Config(), {'test': profile}))
    assert all(result.status != 'fail' for result in results)
    assert any(result.what == 'офлайн-проход' and result.status == 'ok' for result in results)
    assert any(result.what == 'сеть' and result.status == 'skip' for result in results)

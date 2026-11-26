from datetime import UTC, datetime, timedelta

import pytest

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


@pytest.mark.parametrize('origin', ['bot', 'smoke', 'invalid', 'future'])
def test_live_jobicy_cooldown(tmp_path, monkeypatch, origin):
    from part_ats.sources.jobicy import JobicySource
    from part_linkedin import logic
    from scripts import smoke_102

    db_path = tmp_path / 'db.sqlite'
    db = DB(db_path)
    stamp = tmp_path / 'jobbot_smoke_102_jobicy.txt'
    recent = (datetime.now(UTC) - timedelta(minutes=63)).isoformat()
    if origin == 'bot':
        db.set_meta('ats_last_fetch:jobicy', recent)
    else:
        stamp.write_text({'smoke': recent, 'invalid': 'bad',
                          'future': (datetime.now(UTC) + timedelta(hours=1)).isoformat()}[origin])
    db.close()
    monkeypatch.setenv('JOBBOT_SMOKE_ATS', '1')
    monkeypatch.setattr(smoke_102.tempfile, 'gettempdir', lambda: str(tmp_path))
    monkeypatch.setattr(logic, 'default_queries', lambda profiles: [])
    monkeypatch.setattr(JobicySource, 'fetch', lambda *args: pytest.fail('network request'))
    result = smoke_102._live(Install(tmp_path, Config(), {}), db_path)[-1]
    assert result.status == 'skip'
    if origin in ('bot', 'smoke'):
        assert 'мин' in result.detail


def test_live_records_smoke_attempt_before_request(tmp_path, monkeypatch):
    from part_ats.sources.jobicy import JobicySource
    from part_linkedin import logic
    from scripts import smoke_102

    db_path = tmp_path / 'db.sqlite'
    db = DB(db_path)
    db.close()
    stamp = tmp_path / 'jobbot_smoke_102_jobicy.txt'
    monkeypatch.setenv('JOBBOT_SMOKE_ATS', '1')
    monkeypatch.setattr(smoke_102.tempfile, 'gettempdir', lambda: str(tmp_path))
    monkeypatch.setattr(logic, 'default_queries', lambda profiles: [])
    def fetch(*args):
        assert datetime.fromisoformat(stamp.read_text()).tzinfo is not None
        return []
    monkeypatch.setattr(JobicySource, 'fetch', fetch)
    install = Install(tmp_path, Config(), {})
    assert smoke_102._live(install, db_path)[-1].status == 'ok'
    assert smoke_102._live(install, db_path)[-1].status == 'skip'

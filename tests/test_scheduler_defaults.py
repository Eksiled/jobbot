from main import _build_scheduler


def test_scheduler_job_defaults():
    scheduler = _build_scheduler("UTC")
    assert scheduler._job_defaults == {
        "misfire_grace_time": 60,
        "coalesce": True,
        "max_instances": 1,
    }

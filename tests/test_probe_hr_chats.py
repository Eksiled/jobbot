from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from scripts import probe_hr_chats as probe


def test_filter_megagroups_deduplicates_and_excludes_nonpublic():
    chats = [SimpleNamespace(megagroup=True, username="HR"),
             SimpleNamespace(megagroup=True, username="hr"),
             SimpleNamespace(megagroup=False, username="channel"),
             SimpleNamespace(megagroup=True, username=None), SimpleNamespace()]
    assert probe.filter_megagroups(chats) == chats[:1]


def test_summarize_history_counts_rates_and_private_senders(monkeypatch):
    monkeypatch.setattr(probe, "looks_like_job_post", lambda text: text.startswith("JOB"))
    start = datetime(2026, 1, 1, tzinfo=UTC)
    messages = [SimpleNamespace(date=start, message="JOB first\nline", sender_id=42),
                SimpleNamespace(date=start + timedelta(days=2), message="JOB " + "x" * 220, sender_id=42),
                SimpleNamespace(date=start + timedelta(days=1), message="   ", sender_id=99),
                SimpleNamespace(date=start, message="JOB anonymous", sender_id=None)]
    summary = probe.summarize_history(messages)
    assert summary["messages_read"] == 4
    assert summary["first_date"] == start.isoformat()
    assert summary["last_date"] == (start + timedelta(days=2)).isoformat()
    assert summary["messages_per_day"] == 2
    assert summary["vacancy_like_count"] == 3
    assert summary["vacancy_like_per_day"] == 1.5
    assert summary["text_share"] == .75
    assert summary["distinct_vacancy_senders"] == 1
    assert summary["samples"][0] == "JOB first line"
    assert len(summary["samples"][1]) == 200
    assert "42" not in str(summary)


def test_empty_and_zero_span_history():
    empty = probe.summarize_history([])
    assert empty["messages_per_day"] is None
    assert empty["text_share"] is None
    message = SimpleNamespace(date=datetime(2026, 1, 1, tzinfo=UTC), message="", sender_id=None)
    assert probe.summarize_history([message])["vacancy_like_per_day"] is None


@pytest.mark.parametrize("session", ["data/jobbot.session", "data/JOBBOT.SESSION", "data/jobbot"])
def test_refuses_bot_session(session):
    with pytest.raises(SystemExit):
        probe.parse_args(["--session", session, "search", "hr"])


def test_query_and_username_limits():
    assert len(probe.parse_args(["--session", "data/second.session", "search", *["x"] * 5]).queries) == 5
    with pytest.raises(SystemExit):
        probe.parse_args(["--session", "data/second.session", "search", *["x"] * 6])
    assert len(probe.parse_args(["--session", "data/second.session", "read", *["x"] * 3]).usernames) == 3
    with pytest.raises(SystemExit):
        probe.parse_args(["--session", "data/second.session", "read", *["x"] * 4])
    with pytest.raises(SystemExit):
        probe.parse_args(["--session", "data/second.session", "read", "hr", "--limit", "501"])


def test_flood_stops_and_saves_partial_results(monkeypatch, tmp_path):
    import asyncio
    import json

    from telethon.errors import FloodWaitError

    class Client:
        def __init__(self):
            self.calls = 0
            self.disconnected = False

        async def _call(self, sender, request, *args, **kwargs):
            self.calls += 1
            if self.calls == 2:
                raise FloodWaitError(request=request, capture=37)
            return SimpleNamespace(chats=[SimpleNamespace(megagroup=True, username="hr",
                                                           title="HR", participants_count=12)])

        async def __call__(self, request):
            return await self._call(None, request)

        async def disconnect(self):
            self.disconnected = True

    client = Client()

    async def make_client(session):
        return client

    async def no_sleep(seconds):
        pass

    monkeypatch.setattr(probe, "_client", make_client)
    monkeypatch.setattr(probe.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(probe, "OUTPUT_DIR", tmp_path)
    args = probe.parse_args(["--session", "data/second.session", "search", "a", "b", "c"])
    asyncio.run(probe.run(args))
    saved = json.loads(next(tmp_path.glob("search_*.json")).read_text(encoding="utf-8"))
    assert client.calls == 2
    assert client.disconnected
    assert saved["flood_wait_seconds"] == 37
    assert saved["results"][0]["username"] == "hr"

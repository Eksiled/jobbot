from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from core.config import NegationCfg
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


def test_message_record_and_jsonl(tmp_path, caplog):
    import logging

    from telethon.tl.types import MessageEntityTextUrl

    date = datetime(2026, 1, 1, tzinfo=UTC)
    msg = SimpleNamespace(id=12, date=date, message="Vacancy", sender_id=42,
                          sender=SimpleNamespace(username="recruiter"),
                          entities=[MessageEntityTextUrl(offset=0, length=3, url="https://example.com")])
    record = probe.message_record("hr", msg)
    assert record == {"chat": "hr", "id": 12, "date": date.isoformat(), "text": "Vacancy",
                      "sender_id": 42, "sender_username": "@recruiter",
                      "hidden_urls": ["https://example.com"]}
    msg.message = "  "
    assert probe.message_record("hr", msg) is None
    path = tmp_path / "messages.jsonl"
    probe.write_jsonl(path, [record])
    with path.open("a", encoding="utf-8") as output:
        output.write("\n{bad}\n")
    with caplog.at_level(logging.WARNING):
        records, skipped = probe.read_jsonl(path)
    assert records == [record] and skipped == 1
    assert "line 3" in caplog.text


def _app():
    from core.config import Profile

    settings = SimpleNamespace(negation=NegationCfg(), stop_words=[], require_remote=False, use_llm=True,
                               llm_on_keyword_match_only=True)
    # ключи keyword-гейта — из профиля (#148 п.2)
    return SimpleNamespace(cfg=SimpleNamespace(tg_monitor=SimpleNamespace(filter=settings)),
                           profile=Profile(filter_keywords=["recruiter"]))


def test_read_jsonl_rejects_invalid_records(tmp_path, caplog):
    import json
    import logging

    path = tmp_path / "invalid.jsonl"
    records = [{"chat": "hr"}, {"chat": "hr", "text": "x", "date": "bad"},
               {"chat": "hr", "text": "x", "hidden_urls": "https://example.com"},
               {"chat": "hr", "text": "valid", "date": "2026-01-01T00:00:00Z"}]
    path.write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        valid, skipped = probe.read_jsonl(path)
    assert valid == records[3:] and skipped == 3
    assert all(f"line {number}" in caplog.text for number in (1, 2, 3))


def _record(text="recruiter", **kwargs):
    return {"chat": "hr", "text": text, "date": "2026-01-01T00:00:00+00:00",
            "sender_id": None, "sender_username": None, "hidden_urls": [], **kwargs}


class FakeTextGen:
    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail

    def relevance(self, text, profile):
        self.calls += 1
        if self.fail:
            raise RuntimeError("offline")
        return True, "ok"


def test_classification_cap_and_no_llm():
    import asyncio
    import logging

    records = [_record() for _ in range(4)]
    fake = FakeTextGen()
    rows, calls = asyncio.run(probe.classify_records(records, _app(), fake, use_llm=True,
                                                      llm_cap=2, log=logging.getLogger(__name__)))
    assert calls == fake.calls == 2
    assert [row["status"] for row in rows] == ["vacancy", "vacancy", "not_evaluated", "not_evaluated"]
    rows, calls = asyncio.run(probe.classify_records(records + [_record("other")], _app(), fake,
                                                      use_llm=False, llm_cap=2,
                                                      log=logging.getLogger(__name__)))
    assert calls == 0 and fake.calls == 2
    assert [row["status"] for row in rows] == ["vacancy"] * 4 + ["rejected_keyword"]


def test_classification_failure_is_not_evaluated(monkeypatch):
    import asyncio
    import logging

    import part_tg_monitor

    async def no_sleep(seconds):
        pass

    monkeypatch.setattr(part_tg_monitor.asyncio, "sleep", no_sleep)
    fake = FakeTextGen(fail=True)
    rows, calls = asyncio.run(probe.classify_records([_record()], _app(), fake, use_llm=True,
                                                      llm_cap=1, log=logging.getLogger(__name__)))
    assert calls == fake.calls == 1
    assert rows[0]["status"] == "not_evaluated"


def test_classification_enables_llm_even_if_config_disables_it():
    import asyncio
    import logging

    class RejectingTextGen(FakeTextGen):
        def relevance(self, text, profile):
            self.calls += 1
            return False, "not relevant"

    app = _app()
    app.cfg.tg_monitor.filter.use_llm = False
    fake = RejectingTextGen()
    rows, calls = asyncio.run(probe.classify_records([_record()], app, fake, use_llm=True,
                                                      llm_cap=2, log=logging.getLogger(__name__)))
    assert calls == fake.calls == 1
    assert rows[0]["status"] == "rejected_llm"
    assert app.cfg.tg_monitor.filter.use_llm is False


def test_classification_requires_proxy_call_for_verdict(monkeypatch):
    import asyncio
    import logging

    async def keyword_only(ctx, text):
        return "relevant", None, "keyword"

    monkeypatch.setattr(probe, "_classify", keyword_only)
    rows, calls = asyncio.run(probe.classify_records([_record()], _app(), FakeTextGen(), use_llm=True,
                                                      llm_cap=2, log=logging.getLogger(__name__)))
    assert calls == 0 and rows[0]["status"] == "not_evaluated"


def test_summary_contacts_rates_samples_and_totals():
    import asyncio
    import logging

    records = [_record("recruiter @contact", sender_id=1, sender_username="@author"),
               _record("recruiter", sender_id=1, sender_username="@author"),
               _record("recruiter", sender_id=2, date="2026-01-03T00:00:00+00:00"),
               *[_record("recruiter") for _ in range(3)], _record("other", chat="other")]
    rows, _ = asyncio.run(probe.classify_records(records, _app(), None, use_llm=False,
                                                  llm_cap=0, log=logging.getLogger(__name__)))
    report = probe.summarize_filtered(rows, llm=False, llm_cap=0)
    hr = report["chats"]["hr"]
    assert (hr["messages_read"], hr["keyword_passed"], hr["vacancies"]) == (6, 6, 6)
    assert hr["llm_passed"] is None
    assert probe.summarize_filtered(rows, llm=True)["chats"]["hr"]["llm_passed"] == 6
    assert hr["vacancies_per_day"] == 3 and hr["unique_senders"] == 2
    assert (hr["reachable_vacancies"], hr["addressee_from_text"], hr["addressee_from_author"]) == (2, 1, 1)
    assert rows[0]["addressee"] == "@contact" and rows[1]["addressee"] == "@author"
    assert rows[2]["addressee"] is None and not rows[2]["reachable"]
    assert len(hr["samples"]) == 5 and hr["llm"] is False
    assert report["chats"]["other"]["vacancies_per_day"] is None
    assert report["totals"]["messages_read"] == 7


def test_filter_arguments_and_session_requirements():
    assert probe.parse_args(["filter", "messages.jsonl"]).session is None
    with pytest.raises(SystemExit):
        probe.parse_args(["filter", "messages.jsonl", "--llm-cap", "-1"])
    for command in ("search", "read"):
        with pytest.raises(SystemExit):
            probe.parse_args([command, "hr"])


def test_hidden_contact_and_external_apply():
    email = probe.contact_details(_record("recruiter contact hr@example.com"))
    assert email["apply_method"] == "email" and email["reachable"]


def test_hidden_telegram_contact_is_reachable():
    details = probe.contact_details(_record(hidden_urls=["https://t.me/hr_anna"]))
    assert details == {"addressee": "@hr_anna", "addressee_source": "text",
                       "apply_method": "telegram", "reachable": True}


def test_hidden_chat_link_is_excluded():
    details = probe.contact_details(_record(hidden_urls=["https://t.me/hr"]))
    assert details == {"addressee": None, "addressee_source": None,
                       "apply_method": "none", "reachable": False}


def test_hidden_telegram_contact_takes_priority_over_author():
    details = probe.contact_details(_record(hidden_urls=["https://t.me/hr_anna"],
                                            sender_username="author_name"))
    assert details == {"addressee": "@hr_anna", "addressee_source": "text",
                       "apply_method": "telegram", "reachable": True}


def test_llm_retry_failure_counts_both_attempts(monkeypatch):
    import asyncio
    import logging

    import part_tg_monitor

    async def no_sleep(seconds):
        pass

    monkeypatch.setattr(part_tg_monitor.asyncio, "sleep", no_sleep)
    fake = FakeTextGen(fail=True)
    rows, calls = asyncio.run(probe.classify_records([_record()], _app(), fake, use_llm=True,
                                                      llm_cap=2, log=logging.getLogger(__name__)))
    assert calls == fake.calls == 2
    assert rows[0]["status"] == "not_evaluated"


@pytest.mark.parametrize(("groups", "expected"), [({"Balkans": ["Serbia"]}, {"Balkans": ["Serbia"]}),
                                                  ("invalid", "invalid")])
def test_probe_builds_single_attempt_provider(monkeypatch, groups, expected):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from core.config import ModelsCfg

    builder = Mock()
    monkeypatch.setattr(probe, "build_textgen", builder)
    cfg = ModelsCfg(request_attempts=3)
    names = {"Serbia": "Сербия"}
    app = SimpleNamespace(cfg=SimpleNamespace(models=cfg, onboard_form=SimpleNamespace(country_names_ru=names),
                                              scoring_v2=SimpleNamespace(country_groups=groups)), settings=object(),
                          profile=object(), profiles={})
    probe._build_probe_textgen(app, object())
    assert builder.call_args.args[0].request_attempts == 1
    assert builder.call_args.kwargs["country_names_ru"] == names
    assert builder.call_args.kwargs["country_groups"] == expected
    assert cfg.request_attempts == 3

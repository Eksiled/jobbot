"""Фикс B29: entity пула берём из get_dialogs(), НЕ резолвим весь пул через get_entity на старте.

Тестируем чистые хелперы индексации/сопоставления/плана резолвов (без сети/Telethon)."""
from part_tg_monitor import (
    _index_dialogs_by_username,
    _match_channels,
    _plan_startup_resolves,
)


class _Ent:
    def __init__(self, username=None, usernames=None):
        if username is not None:
            self.username = username
        if usernames is not None:
            self.usernames = usernames


class _Uname:
    def __init__(self, username, active=True):
        self.username = username
        self.active = active


class _Dialog:
    def __init__(self, entity):
        self.entity = entity


def test_index_lowercases_usernames():
    idx = _index_dialogs_by_username(
        [_Dialog(_Ent(username="HRHubVacancy")), _Dialog(_Ent(username="tonhunt"))])
    assert set(idx) == {"hrhubvacancy", "tonhunt"}


def test_index_skips_entityless_and_usernameless():
    idx = _index_dialogs_by_username(
        [_Dialog(None), _Dialog(_Ent()), _Dialog(_Ent(username="ok"))])
    assert set(idx) == {"ok"}


def test_index_handles_multi_usernames():
    idx = _index_dialogs_by_username(
        [_Dialog(_Ent(username="main", usernames=[_Uname("Alt1"), _Uname("ALT2")]))])
    assert set(idx) == {"main", "alt1", "alt2"}


def test_index_skips_inactive_usernames():
    idx = _index_dialogs_by_username(
        [_Dialog(_Ent(username="main", usernames=[_Uname("old", active=False)]))])
    assert set(idx) == {"main"}   # неактивный (reserved) username не индексируем


def test_index_empty_safe():
    assert _index_dialogs_by_username(None) == {}
    assert _index_dialogs_by_username([]) == {}


def test_match_entities_and_missing():
    idx = {"hrhubvacancy": "E1", "tonhunt": "E2"}
    entities, missing = _match_channels(["@HRHubVacancy", "@tonhunt", "@notsub"], idx)
    assert entities == ["E1", "E2"]
    assert missing == ["@notsub"]


def test_match_normalizes_at_and_case():
    entities, missing = _match_channels(["foo", "FOO", "@foo"], {"foo": "E"})
    assert entities == ["E", "E", "E"]
    assert missing == []


def test_plan_startup_resolves_caps():
    assert _plan_startup_resolves(["a", "b", "c", "d"], 2) == ["a", "b"]
    assert _plan_startup_resolves(["a"], 10) == ["a"]
    assert _plan_startup_resolves(["a", "b"], 0) == []
    assert _plan_startup_resolves([], 5) == []


def test_saved_messages_digest_needs_no_resolve_or_dialog_entry():
    from telethon.tl.types import InputPeerSelf

    from part_tg_monitor import _local_digest_target
    assert isinstance(_local_digest_target("me", {}), InputPeerSelf)
    assert isinstance(_local_digest_target(" SELF ", {}), InputPeerSelf)


def test_named_digest_uses_only_supplied_dialogs():
    from part_tg_monitor import _local_digest_target
    entity = object()
    assert _local_digest_target("@DIGEST", {"digest": entity}) is entity
    assert _local_digest_target("@missing", {}) is None

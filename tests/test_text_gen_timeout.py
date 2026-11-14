import logging
import threading
import time
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from core.config import ModelsCfg, Profile
from core.text_gen import TextGen, build_textgen


@pytest.fixture
def make_gen(monkeypatch):
    import anthropic
    import ollama
    import openai
    from google import genai

    constructors = {name: Mock() for name in ("deepseek", "gemini", "anthropic", "ollama")}
    monkeypatch.setattr(openai, "OpenAI", constructors["deepseek"])
    monkeypatch.setattr(genai, "Client", constructors["gemini"])
    monkeypatch.setattr(anthropic, "Anthropic", constructors["anthropic"])
    monkeypatch.setattr(ollama, "Client", constructors["ollama"])

    def make(provider, **kwargs):
        gen = TextGen(provider, "gen", "rel", api_key="key", **kwargs)
        gen._sleep = Mock()
        return gen
    return make, constructors


@pytest.mark.parametrize("provider", ["deepseek", "gemini", "anthropic", "ollama"])
def test_construction(make_gen, provider):
    make, constructors = make_gen
    make(provider, request_timeout_sec=12.5, ollama_timeout_sec=123)
    args = constructors[provider].call_args.kwargs
    if provider == "ollama":
        assert args["timeout"] == 123
    elif provider == "gemini":
        assert args["http_options"].timeout == 12500
        assert args["http_options"].retry_options.attempts == 1
    else:
        assert args["timeout"] == 12.5
        assert args["max_retries"] == 0


def endpoint(gen):
    if gen.provider == "deepseek":
        return gen.client.chat.completions.create
    if gen.provider == "gemini":
        return gen.client.models.generate_content
    if gen.provider == "anthropic":
        return gen.client.messages.create
    return gen.client.chat


def response(provider):
    if provider == "deepseek":
        return NS(choices=[NS(message=NS(content="ok"))])
    if provider == "gemini":
        return NS(text="ok")
    return NS(content=[NS(type="text", text="ok")])


@pytest.mark.parametrize("provider", ["deepseek", "gemini", "anthropic"])
def test_retry_success_and_exhaustion(make_gen, provider, caplog):
    make, _ = make_gen
    gen = make(provider, request_attempts=3, retry_pauses_sec=[1, 4])
    call = endpoint(gen)
    call.side_effect = [TimeoutError("first"), response(provider)]
    with caplog.at_level(logging.WARNING, logger="jobbot"):
        assert gen._call("model", "prompt", 20) == "ok"
    gen._sleep.assert_called_once_with(1)
    assert "attempt 1/3" in caplog.text and "TimeoutError" in caplog.text
    call.reset_mock()
    gen._sleep.reset_mock()
    call.side_effect = TimeoutError("offline")
    with caplog.at_level(logging.WARNING, logger="jobbot"):
        with pytest.raises(RuntimeError) as error:
            gen._call("model", "prompt", 20)
    assert isinstance(error.value.__cause__, TimeoutError)
    assert call.call_count == 3
    assert gen._sleep.call_args_list == [((1,),), ((4,),)]
    assert "attempt 3/3" in caplog.text


class StatusError(Exception):
    def __init__(self, status, attribute="status_code"):
        super().__init__("provider error")
        setattr(self, attribute, status)


@pytest.mark.parametrize("provider", ["deepseek", "gemini", "anthropic"])
@pytest.mark.parametrize("status", [401, 402])
def test_non_transient(make_gen, provider, status, caplog):
    make, _ = make_gen
    gen = make(provider)
    endpoint(gen).side_effect = StatusError(status, "code" if provider == "gemini" else "status_code")
    with pytest.raises(RuntimeError):
        gen._call("model", "prompt", 20)
    assert endpoint(gen).call_count == 1
    gen._sleep.assert_not_called()
    records = [record for record in caplog.records if record.name == "jobbot"]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert "retry=False" in records[0].message


def test_abandoned_worker_limit_and_recovery(make_gen, monkeypatch, caplog):
    from core import text_gen

    monkeypatch.setattr(text_gen, "MAX_ABANDONED_CALLS", 2)
    make, _ = make_gen
    gen = make("deepseek", request_attempts=1, request_timeout_sec=0.05)
    release = threading.Event()
    call = endpoint(gen)
    call.side_effect = lambda **kwargs: release.wait()
    try:
        for _ in range(2):
            with pytest.raises(RuntimeError):
                gen._call("model", "prompt", 20)
        workers = list(gen._abandoned_workers)
        assert len(workers) == 2
        caplog.clear()
        with pytest.raises(RuntimeError, match="2 timed-out requests are still hanging"):
            gen._call("model", "prompt", 20)
        assert call.call_count == 2
        gen._sleep.assert_not_called()
        records = [record for record in caplog.records if record.name == "jobbot"]
        assert len(records) == 1 and records[0].levelno == logging.WARNING
        assert "skipped" in records[0].message
    finally:
        release.set()
        for worker in gen._abandoned_workers:
            worker.join(timeout=2)
    assert all(not worker.is_alive() for worker in workers)
    call.side_effect = None
    call.return_value = response("deepseek")
    assert gen._call("model", "prompt", 20) == "ok"
    assert call.call_count == 3


def test_limit_stops_retries_without_pause(make_gen, monkeypatch, caplog):
    from core import text_gen

    monkeypatch.setattr(text_gen, "MAX_ABANDONED_CALLS", 1)
    make, _ = make_gen
    gen = make("deepseek", request_attempts=3, request_timeout_sec=0.05, retry_pauses_sec=[1])
    release = threading.Event()
    endpoint(gen).side_effect = lambda **kwargs: release.wait()
    try:
        with pytest.raises(RuntimeError, match="skipped"):
            gen._call("model", "prompt", 20)
        endpoint(gen).assert_called_once()
        gen._sleep.assert_not_called()
        assert "retry=False" in caplog.text
    finally:
        release.set()
        for worker in gen._abandoned_workers:
            worker.join(timeout=2)


@pytest.mark.parametrize("status", [408, 429, 500])
@pytest.mark.parametrize("pauses,expected", [([7], [7, 7]), ([], [])])
def test_status_retry_and_pause_policy(make_gen, status, pauses, expected):
    make, _ = make_gen
    gen = make("deepseek", request_attempts=3, retry_pauses_sec=pauses)
    endpoint(gen).side_effect = StatusError(status)
    with pytest.raises(RuntimeError):
        gen._call("model", "prompt", 20)
    assert endpoint(gen).call_count == 3
    assert [call.args[0] for call in gen._sleep.call_args_list] == expected


@pytest.mark.parametrize("provider", ["deepseek", "gemini", "anthropic"])
def test_transport_exception_types(make_gen, provider):
    import anthropic
    import httpx
    import openai
    make, _ = make_gen
    gen = make(provider, request_attempts=2, retry_pauses_sec=[])
    request = httpx.Request("POST", "https://example.invalid")
    errors = [httpx.ReadTimeout("timeout", request=request), ConnectionError("offline")]
    if provider == "deepseek":
        errors.append(openai.APIConnectionError(request=request))
    elif provider == "anthropic":
        errors.append(anthropic.APIConnectionError(request=request))
    for error in errors:
        call = endpoint(gen)
        call.reset_mock()
        call.side_effect = [error, response(provider)]
        assert gen._call("model", "prompt", 20) == "ok"
        assert call.call_count == 2


@pytest.mark.parametrize("provider", ["deepseek", "gemini", "anthropic"])
def test_empty_response_is_not_retried(make_gen, provider):
    make, _ = make_gen
    gen = make(provider)
    empty = response(provider)
    if provider == "deepseek":
        empty.choices[0].message.content = ""
    elif provider == "gemini":
        empty.text = ""
    else:
        empty.content = []
    endpoint(gen).return_value = empty
    with pytest.raises(RuntimeError):
        gen._call("model", "prompt", 20)
    endpoint(gen).assert_called_once()
    gen._sleep.assert_not_called()


@pytest.mark.parametrize("method,answer", [
    ("relevance", (True, "fallback")),
    ("match_score", (81, "fallback")),
    ("analyze_vacancy", {"score": 81, "reason": "fallback"}),
])
@pytest.mark.parametrize("has_fallback", [True, False])
def test_provider_failure_uses_fallback(make_gen, method, answer, has_fallback):
    make, _ = make_gen
    fallback = Mock() if has_fallback else None
    if fallback:
        getattr(fallback, method).return_value = answer
    gen = make("deepseek", request_attempts=2, fallback=fallback)
    endpoint(gen).side_effect = TimeoutError("offline")
    if has_fallback:
        assert getattr(gen, method)("vacancy", Profile()) == answer
        getattr(fallback, method).assert_called_once()
    else:
        with pytest.raises(RuntimeError):
            getattr(gen, method)("vacancy", Profile())
    assert endpoint(gen).call_count == 2


def test_ollama_never_retries(make_gen):
    make, _ = make_gen
    gen = make("ollama")
    endpoint(gen).side_effect = TimeoutError("offline")
    with pytest.raises(RuntimeError):
        gen._call("model", "prompt", 20)
    endpoint(gen).assert_called_once()
    gen._sleep.assert_not_called()


@pytest.mark.parametrize("provider", ["deepseek", "gemini", "anthropic"])
def test_hard_deadline_exhausts_attempts(make_gen, provider, caplog):
    make, _ = make_gen
    gen = make(provider, request_attempts=3, request_timeout_sec=0.05, retry_pauses_sec=[])
    release = threading.Event()
    endpoint(gen).side_effect = lambda **kwargs: release.wait()
    started = time.monotonic()
    try:
        with caplog.at_level(logging.WARNING, logger="jobbot"):
            with pytest.raises(RuntimeError) as error:
                gen._call("model", "prompt", 20)
        assert isinstance(error.value.__cause__, TimeoutError)
        assert "no complete response" in str(error.value.__cause__)
        assert endpoint(gen).call_count == 3
        assert "attempt 3/3" in caplog.text
        assert time.monotonic() - started < 2
    finally:
        release.set()


def test_hard_deadline_then_success(make_gen):
    make, _ = make_gen
    gen = make("deepseek", request_attempts=2, request_timeout_sec=0.05, retry_pauses_sec=[])
    release = threading.Event()
    call = endpoint(gen)

    def first(**kwargs):
        release.wait()
        return response("deepseek")

    def invoke(**kwargs):
        if call.call_count == 1:
            return first(**kwargs)
        return response("deepseek")
    call.side_effect = invoke
    try:
        assert gen._call("model", "prompt", 20) == "ok"
        assert call.call_count == 2
    finally:
        release.set()


def test_worker_exception_preserves_cause(make_gen):
    make, _ = make_gen
    gen = make("deepseek")
    failure = StatusError(401)
    endpoint(gen).side_effect = failure
    with pytest.raises(RuntimeError) as error:
        gen._call("model", "prompt", 20)
    assert error.value.__cause__ is failure
    endpoint(gen).assert_called_once()


@pytest.mark.parametrize("values", [
    {"request_attempts": 0}, {"request_attempts": -1},
    {"request_timeout_sec": 0}, {"request_timeout_sec": -1},
    {"ollama_timeout_sec": 0}, {"ollama_timeout_sec": -1},
    {"retry_pauses_sec": [0, -0.1]},
])
def test_direct_constructor_rejects_invalid_values(values):
    with pytest.raises(ValueError):
        TextGen("deepseek", "gen", "rel", api_key="key", **values)


def test_config_defaults_and_validation():
    cfg = ModelsCfg()
    assert (cfg.request_timeout_sec, cfg.request_attempts, cfg.retry_pauses_sec, cfg.ollama_timeout_sec) == (60, 3, [2, 6], 300)
    for values in ({"request_timeout_sec": 0}, {"ollama_timeout_sec": -1},
                   {"request_attempts": 0}, {"retry_pauses_sec": [-0.1]}):
        with pytest.raises(ValidationError):
            ModelsCfg(**values)


def test_factory_passes_options_to_both_providers(monkeypatch):
    from core import text_gen
    constructor = Mock(side_effect=[NS(), NS()])
    monkeypatch.setattr(text_gen, "TextGen", constructor)
    cfg = ModelsCfg(provider="deepseek", request_timeout_sec=5, request_attempts=2,
                    retry_pauses_sec=[0.5], ollama_timeout_sec=44)
    build_textgen(cfg, NS(deepseek_api_key="key"))
    assert constructor.call_count == 2
    for call in constructor.call_args_list:
        assert {key: call.kwargs[key] for key in ("request_timeout_sec", "request_attempts", "retry_pauses_sec", "ollama_timeout_sec")} == {
            "request_timeout_sec": 5, "request_attempts": 2,
            "retry_pauses_sec": [0.5], "ollama_timeout_sec": 44}

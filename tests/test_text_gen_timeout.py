import asyncio
import logging
import socketserver
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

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
    monkeypatch.setattr(openai, "AsyncOpenAI", constructors["deepseek"])
    monkeypatch.setattr(genai, "Client", constructors["gemini"])
    monkeypatch.setattr(anthropic, "AsyncAnthropic", constructors["anthropic"])
    monkeypatch.setattr(ollama, "Client", constructors["ollama"])

    def make(provider, **kwargs):
        gen = TextGen(provider, "gen", "rel", api_key="key", **kwargs)
        if provider != "ollama":
            gen.client = constructors[provider].return_value
            target = (gen.client.chat.completions if provider == "deepseek" else
                      gen.client.aio.models if provider == "gemini" else gen.client.messages)
            setattr(target, "generate_content" if provider == "gemini" else "create", AsyncMock())
        gen._sleep = Mock()
        return gen
    return make, constructors


@pytest.mark.parametrize("provider", ["deepseek", "gemini", "anthropic", "ollama"])
def test_construction(make_gen, provider, monkeypatch):
    import httpx
    async_client = Mock(wraps=httpx.AsyncClient)
    if provider == "gemini":
        monkeypatch.setattr(httpx, "AsyncClient", async_client)
    make, constructors = make_gen
    gen = make(provider, request_timeout_sec=12.5, connect_timeout_sec=3, ollama_timeout_sec=123)
    if provider != "ollama":
        del gen.client
        gen._retry_cloud(provider, "model", AsyncMock(return_value=None))
    args = constructors[provider].call_args.kwargs
    if provider == "ollama":
        assert args["timeout"] == 123
    elif provider == "gemini":
        assert args["http_options"].timeout == 12500
        client = args["http_options"].httpx_async_client
        assert client.trust_env
        assert not args["http_options"].async_client_args
        async_client.assert_called_once_with()
        assert args["http_options"].retry_options.attempts == 1
    else:
        assert args["timeout"].read == 12.5
        assert args["timeout"].connect == 3
        assert args["max_retries"] == 0


def endpoint(gen):
    if gen.provider == "deepseek":
        return gen.client.chat.completions.create
    if gen.provider == "gemini":
        return gen.client.aio.models.generate_content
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
    {"request_timeout_sec": 0}, {"request_timeout_sec": -1}, {"connect_timeout_sec": 0},
    {"ollama_timeout_sec": 0}, {"ollama_timeout_sec": -1},
    {"retry_pauses_sec": [0, -0.1]},
])
def test_direct_constructor_rejects_invalid_values(values):
    with pytest.raises(ValueError):
        TextGen("deepseek", "gen", "rel", api_key="key", **values)


def test_config_defaults_and_validation():
    cfg = ModelsCfg()
    assert (cfg.request_timeout_sec, cfg.connect_timeout_sec, cfg.request_attempts, cfg.retry_pauses_sec, cfg.ollama_timeout_sec) == (60, 5, 3, [2, 6], 300)
    for values in ({"request_timeout_sec": 0}, {"connect_timeout_sec": 0}, {"ollama_timeout_sec": -1},
                   {"request_attempts": 0}, {"retry_pauses_sec": [-0.1]}):
        with pytest.raises(ValidationError):
            ModelsCfg(**values)


def test_factory_passes_options_to_both_providers(monkeypatch):
    from core import text_gen
    constructor = Mock(side_effect=[NS(), NS()])
    monkeypatch.setattr(text_gen, "TextGen", constructor)
    cfg = ModelsCfg(provider="deepseek", request_timeout_sec=5, connect_timeout_sec=2, request_attempts=2,
                    retry_pauses_sec=[0.5], ollama_timeout_sec=44)
    build_textgen(cfg, NS(deepseek_api_key="key"))
    assert constructor.call_count == 2
    for call in constructor.call_args_list:
        assert {key: call.kwargs[key] for key in ("request_timeout_sec", "connect_timeout_sec", "request_attempts", "retry_pauses_sec", "ollama_timeout_sec")} == {
            "request_timeout_sec": 5, "connect_timeout_sec": 2, "request_attempts": 2,
            "retry_pauses_sec": [0.5], "ollama_timeout_sec": 44}


@pytest.mark.parametrize("provider", ["deepseek", "gemini"])
def test_deadline_closes_each_connection(monkeypatch, provider):
    from core import text_gen

    closed = []
    all_closed = threading.Event()
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(10)
            data = b""
            while b"\r\n\r\n" not in data:
                data += self.request.recv(4096)
            headers, body = data.split(b"\r\n\r\n", 1)
            length = next(int(line.split(b":", 1)[1]) for line in headers.split(b"\r\n")
                          if line.lower().startswith(b"content-length:"))
            while len(body) < length:
                body += self.request.recv(4096)
            self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                                 b"Content-Length: 999999\r\n\r\n")
            self.request.settimeout(0.05)
            while True:
                try:
                    if self.request.recv(1) == b"":
                        closed.append(True)
                        if len(closed) == 2:
                            all_closed.set()
                        return
                except TimeoutError:
                    try:
                        self.request.sendall(b"\n")
                    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                        closed.append(True)
                        if len(closed) == 2:
                            all_closed.set()
                        return
                except (ConnectionResetError, ConnectionAbortedError):
                    closed.append(True)
                    if len(closed) == 2:
                        all_closed.set()
                    return

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True
        allow_reuse_address = True

    before = {t for t in threading.enumerate() if not t.daemon}
    with Server(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        if provider == "deepseek":
            monkeypatch.setattr(text_gen, "DEEPSEEK_BASE_URL", base_url)
        else:
            from google import genai
            original = genai.Client

            def local_client(**kwargs):
                kwargs["http_options"].base_url = base_url
                return original(**kwargs)

            monkeypatch.setattr(genai, "Client", local_client)
        gen = TextGen(provider, "gen", "rel", api_key="test", request_timeout_sec=1,
                      request_attempts=2, retry_pauses_sec=[])
        try:
            with pytest.raises(RuntimeError) as error:
                gen._call("model", "prompt", 20)
            assert isinstance(error.value.__cause__, TimeoutError)
            # wait_for completes only after the transport cancellation has unwound.
            assert all_closed.wait(10)
            server.shutdown()
            thread.join()
            assert len(closed) == 2
            assert {t for t in threading.enumerate() if not t.daemon} <= before
        finally:
            if thread.is_alive():
                server.shutdown()
                thread.join()


def test_gemini_thinking_warning_once(monkeypatch, caplog, make_gen):
    from google.genai import types
    monkeypatch.setattr(types, "ThinkingConfig", Mock(side_effect=ValueError("unsupported")))
    make, _ = make_gen
    with caplog.at_level(logging.WARNING, logger="jobbot"):
        gen = make("gemini")
        endpoint(gen).return_value = response("gemini")
        assert gen._call("model", "prompt", 20) == "ok"
        assert gen._call("model", "prompt", 20) == "ok"
    warnings = [r for r in caplog.records if "thinking configuration unavailable" in r.message]
    assert len(warnings) == 1 and "ValueError: unsupported" in warnings[0].message
    assert warnings[0].exc_info is None


def test_calls_from_running_loop_and_concurrent_threads_share_loop(make_gen):
    make, _ = make_gen
    gen = make("deepseek")
    endpoint(gen).return_value = response("deepseek")

    async def invoke():
        return gen._call("model", "prompt", 20)

    assert asyncio.run(invoke()) == "ok"
    loop = gen._cloud_loop()
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(lambda _: gen._call("model", "prompt", 20), range(8)))
    assert results == ["ok"] * 8
    assert gen._cloud_loop() is loop


def test_cloud_loop_shared_between_instances(make_gen):
    make, _ = make_gen
    before = len([t for t in threading.enumerate() if t.name == "textgen-async"])
    first, second = make("deepseek"), make("deepseek")
    for gen in (first, second):
        endpoint(gen).return_value = response("deepseek")
        assert gen._call("model", "prompt", 20) == "ok"
    assert first._cloud_loop() is second._cloud_loop()
    assert len([t for t in threading.enumerate() if t.name == "textgen-async"]) <= max(before, 1)


def test_concurrent_first_calls_construct_one_client(monkeypatch):
    import openai

    client = NS(chat=NS(completions=NS(create=AsyncMock(return_value=response("deepseek")))))
    constructor = Mock(return_value=client)
    monkeypatch.setattr(openai, "AsyncOpenAI", constructor)
    gen = TextGen("deepseek", "gen", "rel", api_key="key")
    barrier = threading.Barrier(8)

    def invoke(_):
        barrier.wait()
        return gen._call("model", "prompt", 20)

    with ThreadPoolExecutor(max_workers=8) as executor:
        assert list(executor.map(invoke, range(8))) == ["ok"] * 8
    constructor.assert_called_once()


def test_httpx2_transport_error_is_retried(make_gen):
    httpx2 = pytest.importorskip("httpx2")
    make, _ = make_gen
    gen = make("deepseek", request_attempts=2, retry_pauses_sec=[])
    endpoint(gen).side_effect = [httpx2.TransportError("reset"), response("deepseek")]
    assert gen._call("model", "prompt", 20) == "ok"
    assert endpoint(gen).call_count == 2

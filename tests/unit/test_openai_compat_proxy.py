"""An endpoint's proxy (ADR-0024, decision 72).

A machine that reaches the internet only through an HTTP proxy, such as a
cloud container, names that proxy in the endpoints file. These tests run a
fake CONNECT proxy on 127.0.0.1: no test opens a socket to anything else.
What they hold in place:

* the proxy only ever sees a ``CONNECT host:443`` line, never a header of
  ours, and never the key: the TLS session is with the host;
* a proxy is never taken from ``HTTPS_PROXY`` or any other variable;
* a refused tunnel is a clear, non-retried error that quotes neither the key
  nor the proxy's address;
* the file accepts only ``http://HOST:PORT``, and only for an https endpoint
  on another machine.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from tests.conftest import run
from tests.contract import fake_openai as wire
from vanthor.core.errors import ConfigurationError, ProviderError
from vanthor.core.messages import Message
from vanthor.gateway.factory import ProviderConfig, build_provider
from vanthor.gateway.openai_compat import (
    Endpoint,
    OpenAICompatProvider,
    load_endpoints,
    normalize_proxy_url,
)
from vanthor.gateway.provider import ModelRequest

KEY = wire.FAKE_API_KEY
HOST = "openrouter.ai"
REQUEST = ModelRequest(
    model="some/model-1", system="Be brief.", messages=(Message.user("hi"),), max_output_tokens=16
)


class FakeProxy:
    """A one-connection-at-a-time CONNECT proxy that records what it is sent.

    ``answer`` is the status line it gives the CONNECT. After a 200 it keeps
    what the client sends next (the TLS hello) and closes: it never reaches
    any host, so the handshake fails on the client's side.
    """

    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.requests: list[bytes] = []
        self.after: list[bytes] = []
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(0.05)
        self._stop = threading.Event()
        self.port = self._listener.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> FakeProxy:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join(5)
        self._listener.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with client:
                client.settimeout(5)
                head = b""
                while b"\r\n\r\n" not in head:
                    chunk = client.recv(4096)
                    if not chunk:
                        break
                    head += chunk
                self.requests.append(head)
                client.sendall(f"HTTP/1.1 {self.answer}\r\n\r\n".encode())
                if self.answer.startswith("200"):
                    try:
                        self.after.append(client.recv(65536))
                    except OSError:
                        self.after.append(b"")


@pytest.fixture
def accepting() -> Iterator[FakeProxy]:
    with FakeProxy("200 Connection established") as proxy:
        yield proxy


@pytest.fixture
def refusing() -> Iterator[FakeProxy]:
    with FakeProxy("403 Forbidden") as proxy:
        yield proxy


def provider_through(proxy: FakeProxy, **options: Any) -> OpenAICompatProvider:
    settings: dict[str, Any] = {"timeout_seconds": 5, "api_key": SecretStr(KEY), **options}
    return OpenAICompatProvider(
        name="openrouter", base_url=f"https://{HOST}/api/v1", proxy=proxy.url, **settings
    )


def call_fails(provider: OpenAICompatProvider) -> ProviderError:
    with pytest.raises(ProviderError) as caught:
        run(provider.complete(REQUEST))
    return caught.value


# ================================================================ the tunnel
def test_the_proxy_sees_only_a_connect_line_for_the_host_and_never_the_key(accepting):
    failure = call_fails(provider_through(accepting))
    assert len(accepting.requests) == 1
    head = accepting.requests[0]
    first, *headers = head.decode("latin-1").split("\r\n")
    assert first == f"CONNECT {HOST}:443 HTTP/1.1"
    # Only the Host header of the CONNECT: no Authorization, no body.
    named = [line.split(":", 1)[0].lower() for line in headers if line]
    assert named == ["host"]
    assert KEY.encode() not in head
    assert KEY not in failure.message


def test_tls_is_with_the_host_not_the_proxy(accepting):
    call_fails(provider_through(accepting))
    hello = accepting.after[0]
    # A TLS handshake record (0x16), whose server name is the host's.
    assert hello[:1] == b"\x16"
    assert HOST.encode() in hello
    assert KEY.encode() not in hello


def test_a_refused_tunnel_is_clear_not_retried_and_quotes_no_key_or_proxy(refusing):
    failure = call_fails(provider_through(refusing))
    assert failure.retryable is False
    assert "refused the tunnel" in failure.message and "HTTP 403" in failure.message
    assert "nothing was sent" in failure.message
    assert KEY not in failure.message
    assert str(refusing.port) not in failure.message


def test_a_proxy_that_is_not_there_is_a_retryable_connection_failure():
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
    provider = OpenAICompatProvider(
        name="openrouter",
        base_url=f"https://{HOST}/api/v1",
        api_key=SecretStr(KEY),
        proxy=f"http://127.0.0.1:{port}",
        timeout_seconds=5,
    )
    failure = call_fails(provider)
    assert failure.retryable is True and failure.unmetered is False
    assert "proxy" in failure.message and str(port) not in failure.message


def test_a_proxy_in_the_environment_is_never_used(accepting, monkeypatch):
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, accepting.url)
    # ".invalid" never resolves (RFC 6761): without the proxy the call fails
    # at name lookup, and the proxy is never contacted.
    provider = OpenAICompatProvider(
        name="x", base_url="https://vanthor.invalid/v1", api_key=SecretStr(KEY), timeout_seconds=5
    )
    call_fails(provider)
    assert accepting.requests == []


# ============================================================ the file's rule
@pytest.mark.parametrize(
    ("written", "normal"),
    [
        ("http://127.0.0.1:33041", "http://127.0.0.1:33041"),
        ("http://proxy.example.test:3128/", "http://proxy.example.test:3128"),
        ("http://[::1]:8080", "http://[::1]:8080"),
    ],
)
def test_a_proxy_is_http_host_and_port(written, normal):
    assert normalize_proxy_url(written) == normal


@pytest.mark.parametrize(
    "written",
    [
        "https://proxy.example.test:3128",  # a TLS proxy is not supported
        "socks5://proxy.example.test:1080",
        "http://proxy.example.test",  # no port
        f"http://user:{KEY}@proxy.example.test:3128",  # a secret in the file
        "http://user@proxy.example.test:3128",
        "http://proxy.example.test:3128/path",
        "http://proxy.example.test:3128?x=1",
        "http://proxy.example.test:99999",
        "proxy.example.test:3128",
    ],
)
def test_anything_else_is_refused_and_not_quoted(written):
    with pytest.raises(ValueError) as caught:
        normalize_proxy_url(written)
    assert KEY not in str(caught.value) and written not in str(caught.value)


def test_a_proxy_is_only_for_an_https_endpoint_on_another_machine():
    Endpoint(name="a", base_url="https://openrouter.ai/api/v1", proxy="http://127.0.0.1:1")
    for base_url in ("http://127.0.0.1:8080/v1", "https://localhost/v1"):
        with pytest.raises(ValidationError):
            Endpoint(name="a", base_url=base_url, proxy="http://127.0.0.1:1")
        with pytest.raises(ConfigurationError):
            OpenAICompatProvider(name="a", base_url=base_url, proxy="http://127.0.0.1:1")


def test_the_endpoints_file_carries_the_proxy_to_the_provider(tmp_path: Path, accepting):
    path = tmp_path / "endpoints.json"
    path.write_text(
        '{"endpoints": [{"name": "openrouter", "base_url": "https://openrouter.ai/api/v1", '
        f'"key_env": "VANTHOR_OPENROUTER_API_KEY", "proxy": "{accepting.url}", '
        '"stream": false}]}',
        encoding="utf-8",
    )
    endpoints = load_endpoints(path)
    assert endpoints[0].proxy == accepting.url
    provider = build_provider(
        ProviderConfig(
            provider="compat_openrouter",
            model="some/model-1",
            endpoints=endpoints,
            endpoint_keys={"openrouter": SecretStr(KEY)},
        )
    )
    with pytest.raises(ProviderError):
        run(provider.complete(REQUEST))
    assert accepting.requests[0].startswith(f"CONNECT {HOST}:443 ".encode())


def test_without_a_proxy_nothing_changes():
    assert Endpoint(name="a", base_url="https://openrouter.ai/api/v1").proxy is None


def test_a_key_written_as_the_proxy_is_refused_and_not_quoted():
    with pytest.raises(ConfigurationError) as caught:
        OpenAICompatProvider(
            name="a",
            base_url="https://openrouter.ai/api/v1",
            api_key=SecretStr("sk-or-abc123"),
            proxy="http://sk-or-abc123:3128",
        )
    assert "sk-or-abc123" not in caught.value.message

"""The Ollama embedding client, against a fake server on a real socket (ADR-0017).

No test here reaches a real Ollama. The server is the scripted one the Ollama
chat adapter's tests use, so status codes, timeouts, redirects and oversized
bodies are real HTTP, not patched functions.
"""

from __future__ import annotations

import json
import time

import pytest

from tests.contract.fake_http import Reply, ScriptedHttpServer, json_reply, unused_local_url
from tests.contract.fake_ollama import embed_reply, error_reply
from vanthor.core.errors import ConfigurationError, EmbeddingError
from vanthor.gateway.embeddings import OllamaEmbedder
from vanthor.memory.retrieval import Embedder


@pytest.fixture
def server():
    with ScriptedHttpServer() as running:
        yield running


def embedder(server: ScriptedHttpServer, **options) -> OllamaEmbedder:
    return OllamaEmbedder(model="embed-model", base_url=server.url, **options)


def test_it_satisfies_the_embedder_protocol_without_importing_memory(server):
    assert isinstance(embedder(server), Embedder)
    assert embedder(server).model == "embed-model"
    assert embedder(server).base_url == server.url


def test_texts_go_to_api_embed_and_vectors_come_back_in_order(server):
    server.enqueue(embed_reply([0.1, 0.2, 0.3], [1, 2, 3]))
    vectors = embedder(server).embed(["first text", "second text"])
    assert vectors == [[0.1, 0.2, 0.3], [1.0, 2.0, 3.0]]
    assert all(isinstance(value, float) for vector in vectors for value in vector)
    request = server.last_request
    assert (request.method, request.path) == ("POST", "/api/embed")
    assert request.json() == {"model": "embed-model", "input": ["first text", "second text"]}
    assert request.headers["content-type"] == "application/json"
    assert request.headers["user-agent"] == "vanthor"


def test_many_texts_are_sent_in_batches(server):
    server.enqueue(embed_reply([1.0], [2.0]), embed_reply([3.0], [4.0]), embed_reply([5.0]))
    vectors = embedder(server, batch_size=2).embed(["a", "b", "c", "d", "e"])
    assert vectors == [[1.0], [2.0], [3.0], [4.0], [5.0]]
    assert [request.json()["input"] for request in server.requests] == [
        ["a", "b"],
        ["c", "d"],
        ["e"],
    ]


def test_no_texts_means_no_request(server):
    assert embedder(server).embed([]) == []
    assert server.requests == []


def test_unicode_text_survives_the_wire(server):
    server.enqueue(embed_reply([1.0]))
    embedder(server).embed(["déjà vu — 日本語"])
    assert server.last_request.json()["input"] == ["déjà vu — 日本語"]


# ---------------------------------------------------------------- failures
def test_a_refused_connection_is_an_embedding_error():
    client = OllamaEmbedder(model="m", base_url=unused_local_url())
    with pytest.raises(EmbeddingError, match="cannot connect to ollama"):
        client.embed(["text"])


def test_a_server_that_never_answers_times_out(server):
    server.enqueue(Reply(hang=True))
    with pytest.raises(EmbeddingError, match=r"timed out after 0\.2s"):
        embedder(server, timeout_seconds=0.2).embed(["text"])


def test_a_server_that_trickles_the_body_hits_the_deadline(server):
    body = json.dumps({"embeddings": [[1.0] * 50]}).encode()
    server.enqueue(Reply(body=body, drip_seconds=0.05))
    with pytest.raises(EmbeddingError, match=r"within 0\.3s|timed out"):
        embedder(server, timeout_seconds=0.3).embed(["text"])


def test_a_server_that_trickles_the_headers_hits_the_deadline(server):
    """Review finding M3: the deadline covers the headers, not only the body.

    One byte every 50 ms never trips a per-read socket timeout of 0.3 s, and
    the headers below would take four seconds to arrive that way.
    """
    server.enqueue(
        Reply(body=json.dumps({"embeddings": [[1.0]]}).encode(), header_drip_seconds=0.05)
    )
    started = time.monotonic()
    with pytest.raises(EmbeddingError, match=r"timed out after 0\.3s"):
        embedder(server, timeout_seconds=0.3).embed(["text"])
    assert time.monotonic() - started < 1.5


def test_a_server_that_trickles_an_error_body_hits_the_deadline(server):
    """Review finding M3: the body of an error response is under the deadline too."""
    body = json.dumps({"error": "x" * 200}).encode()
    server.enqueue(Reply(status=500, body=body, drip_seconds=0.05))
    started = time.monotonic()
    with pytest.raises(EmbeddingError, match=r"timed out after 0\.3s"):
        embedder(server, timeout_seconds=0.3).embed(["text"])
    assert time.monotonic() - started < 1.5


def test_the_deadline_is_one_budget_for_the_whole_exchange(server):
    # Slow headers and then a slow body: each alone would fit, together they don't.
    body = json.dumps({"embeddings": [[1.0] * 40]}).encode()
    server.enqueue(Reply(body=body, drip_seconds=0.01, header_drip_seconds=0.005))
    started = time.monotonic()
    with pytest.raises(EmbeddingError, match="timed out"):
        embedder(server, timeout_seconds=0.6).embed(["text"])
    assert time.monotonic() - started < 2.0


def test_slow_headers_inside_the_deadline_are_fine(server):
    server.enqueue(
        Reply(body=json.dumps({"embeddings": [[1.0, 2.0]]}).encode(), header_drip_seconds=0.001)
    )
    assert embedder(server, timeout_seconds=5).embed(["text"]) == [[1.0, 2.0]]


def test_a_missing_model_says_how_to_get_it(server):
    server.enqueue(error_reply(404, 'model "embed-model" not found'))
    with pytest.raises(EmbeddingError) as failure:
        embedder(server).embed(["text"])
    message = failure.value.message
    assert "HTTP 404" in message and "not found" in message
    assert "ollama pull embed-model" in message


@pytest.mark.parametrize("status", [400, 401, 429, 500, 503])
def test_an_error_status_is_an_embedding_error(server, status):
    server.enqueue(Reply(status=status, body=b"<html>not json</html>"))
    with pytest.raises(EmbeddingError, match=f"HTTP {status}"):
        embedder(server).embed(["text"])


def test_a_redirect_is_an_error_and_is_not_followed(server):
    # Following it would send document text to whatever the Location says.
    with ScriptedHttpServer() as elsewhere:
        elsewhere.enqueue(embed_reply([1.0]))
        server.enqueue(Reply(status=302, headers={"Location": f"{elsewhere.url}/api/embed"}))
        with pytest.raises(EmbeddingError, match="HTTP 302"):
            embedder(server).embed(["confidential text"])
        assert elsewhere.requests == []


def test_proxy_environment_variables_are_ignored(server, monkeypatch):
    # If the client honored these, the request would go to a dead address.
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, unused_local_url())
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    server.enqueue(embed_reply([1.0, 2.0]))
    assert embedder(server).embed(["text"]) == [[1.0, 2.0]]
    assert len(server.requests) == 1


def test_an_oversized_response_is_refused(server):
    server.enqueue(embed_reply([0.123456789] * 5000))
    with pytest.raises(EmbeddingError, match="exceeded the 1000-byte limit"):
        embedder(server, max_response_bytes=1000).embed(["text"])


@pytest.mark.parametrize(
    ("reply", "problem"),
    [
        (Reply(body=b"not json"), "not valid JSON"),
        (Reply(body=b'{"embeddings": [[NaN]]}'), "not valid JSON"),  # NaN is not JSON
        (json_reply([[1.0]]), "not a JSON object"),
        (json_reply({"error": "model is loading"}), "reported an error: model is loading"),
        (json_reply({}), "wrong number of embeddings"),
        (json_reply({"embeddings": "nope"}), "wrong number of embeddings"),
        (embed_reply([1.0], [2.0]), "wrong number of embeddings"),  # two for one text
        (json_reply({"embeddings": [[]]}), "not a list of numbers"),
        (json_reply({"embeddings": ["abc"]}), "not a list of numbers"),
        (json_reply({"embeddings": [[1.0, "2"]]}), "not a list of numbers"),
        (json_reply({"embeddings": [[1.0, True]]}), "not a list of numbers"),
        (json_reply({"embeddings": [[1.0, None]]}), "not a list of numbers"),
        (json_reply({"embeddings": [[1.0] * 8193]}), "not a list of numbers"),
        (json_reply({"embeddings": [[0.0, 0.0]]}), "all zeros"),
        # Finite in a float64, and too large for the float32 a vector is stored as.
        (Reply(body=b'{"embeddings": [[1e300, 1.0]]}'), "outside the float32 range"),
        (Reply(body=b'{"embeddings": [[1.0, -3.5e38]]}'), "outside the float32 range"),
        (json_reply({"embeddings": [[10**400]]}), "failed unexpectedly (OverflowError)"),
    ],
)
def test_an_unusable_response_is_an_embedding_error(server, reply, problem):
    server.enqueue(reply)
    with pytest.raises(EmbeddingError) as failure:
        embedder(server).embed(["text"])
    assert problem in failure.value.message


def test_vectors_of_different_lengths_are_refused(server):
    server.enqueue(embed_reply([1.0, 2.0], [1.0, 2.0, 3.0]))
    with pytest.raises(EmbeddingError, match="different dimensions"):
        embedder(server).embed(["a", "b"])
    # Across batches too.
    server.enqueue(embed_reply([1.0, 2.0]), embed_reply([1.0]))
    with pytest.raises(EmbeddingError, match="different dimensions"):
        embedder(server, batch_size=1).embed(["a", "b"])


def test_an_error_never_quotes_the_text_being_embedded(server):
    secret = "the launch code is 0000"
    for reply in (error_reply(500, "boom"), Reply(body=b"garbage"), json_reply({})):
        server.enqueue(reply)
        with pytest.raises(EmbeddingError) as failure:
            embedder(server).embed([secret])
        assert secret not in failure.value.message


def test_provider_error_text_is_clipped_and_flattened(server):
    server.enqueue(error_reply(500, "line one\nline two\x1b[2J" + "x" * 1000))
    with pytest.raises(EmbeddingError) as failure:
        embedder(server).embed(["text"])
    message = failure.value.message
    assert "\n" not in message and "\x1b" not in message and len(message) < 400


# ---------------------------------------------------------------- configuration
@pytest.mark.parametrize(
    "options",
    [
        {"model": " "},
        {"base_url": "file:///etc/passwd"},
        {"base_url": "ftp://example.test"},
        {"base_url": "http://user:secret@127.0.0.1:11434"},
        {"timeout_seconds": 0},
        {"max_response_bytes": 0},
        {"batch_size": 0},
    ],
)
def test_bad_configuration_is_refused_at_construction(options):
    with pytest.raises(ConfigurationError):
        OllamaEmbedder(**({"model": "m"} | options))


def test_an_https_base_url_gets_certificate_verification():
    client = OllamaEmbedder(model="m", base_url="https://127.0.0.1:1")
    assert client._tls is not None and client._tls.check_hostname is True
    with pytest.raises(EmbeddingError):
        client.embed(["text"])  # nothing listens there: an error, not an exception

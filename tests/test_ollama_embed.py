"""embed_texts over a real socket, against a listener that answers as ollama's /api/embed does.

The response follows ollama's published API reference for `POST /api/embed`: the model's name,
and `embeddings` holding one vector per input, in input order. An error answers with its status
and a JSON body holding `error`.
"""

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer

import pytest

from indy import config
from indy import ollama


class OllamaEmbedHandler(BaseHTTPRequestHandler):
    requests: list[tuple[str, dict]] = []
    # The statuses the next requests are answered with, in order, before the listener embeds.
    failures: list[int] = []

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.requests.append((self.path, body))
        if self.failures:
            status = self.failures.pop(0)
            payload = json.dumps({'error': f'status {status}'}).encode()
        else:
            status = 200
            vectors = [[float(position + 1)] * config.EMBEDDING_DIM for position in range(len(body['input']))]
            payload = json.dumps({'model': body['model'], 'embeddings': vectors}).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def no_retry_pause(monkeypatch):
    """Each attempt that the client waits after, with no wait taken."""
    pauses: list[int] = []

    def record(attempt: int, retry_after: str | None) -> float:
        pauses.append(attempt)
        return 0.0

    monkeypatch.setattr(ollama, 'retry_pause_seconds', record)
    return pauses


@pytest.fixture
def no_proxy(monkeypatch):
    for variable in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):
        monkeypatch.delenv(variable, raising=False)


@pytest.fixture
def ollama_listener(monkeypatch, no_proxy, no_retry_pause):
    """A listener on a free loopback port, with the ollama client pointed at it and no proxy in between."""
    OllamaEmbedHandler.requests = []
    OllamaEmbedHandler.failures = []
    server = ThreadingHTTPServer(('127.0.0.1', 0), OllamaEmbedHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(ollama, 'OLLAMA_HOST', f'http://127.0.0.1:{server.server_address[1]}')
    ollama.ollama_client.cache_clear()
    yield OllamaEmbedHandler.requests
    ollama.ollama_client.cache_clear()
    server.shutdown()
    server.server_close()


def test_embed_texts_sends_ollamas_request_and_returns_each_inputs_vector_in_order(ollama_listener):
    vectors = ollama.embed_texts(['a', 'b'])

    assert ollama_listener == [('/api/embed', {'model': ollama.OLLAMA_MODEL, 'input': ['a', 'b']})]
    assert vectors == [[1.0] * config.EMBEDDING_DIM, [2.0] * config.EMBEDDING_DIM]


@pytest.mark.parametrize(
    ('failures', 'requests', 'raised'),
    [
        ([503, 503], 3, None),
        ([429, 502, 504], 3, ollama.OllamaUnreachableError),
        ([500], 1, ollama.EmbeddingError),
    ],
    ids=['busy twice then embeds', 'busy on every attempt', 'refusal is not retried'],
)
def test_embed_texts_retries_a_busy_ollama_three_times_and_takes_a_500_as_its_answer(ollama_listener, failures, requests, raised):
    OllamaEmbedHandler.failures = list(failures)

    if raised is None:
        assert ollama.embed_texts(['a']) == [[1.0] * config.EMBEDDING_DIM]
    else:
        with pytest.raises(raised) as caught:
            ollama.embed_texts(['a'])
        assert type(caught.value) is raised

    assert len(ollama_listener) == requests


def test_embed_texts_tries_a_refused_connection_three_times_then_reports_no_answer(monkeypatch, no_proxy, no_retry_pause):
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(ollama, 'OLLAMA_HOST', f'http://127.0.0.1:{port}')
    ollama.ollama_client.cache_clear()

    with pytest.raises(ollama.OllamaUnreachableError):
        ollama.embed_texts(['a'])

    ollama.ollama_client.cache_clear()
    assert no_retry_pause == [1, 2]

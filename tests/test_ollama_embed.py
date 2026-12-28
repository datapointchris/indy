"""embed_texts over a real socket, against a listener that answers as ollama's /api/embed does.

The response follows ollama's published API reference for `POST /api/embed`: the model's name,
and `embeddings` holding one vector per input, in input order.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer

import pytest

from indy import config
from indy import service


class OllamaEmbedHandler(BaseHTTPRequestHandler):
    requests: list[tuple[str, dict]] = []

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.requests.append((self.path, body))
        vectors = [[float(position + 1)] * config.EMBEDDING_DIM for position in range(len(body['input']))]
        payload = json.dumps({'model': body['model'], 'embeddings': vectors}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def ollama_listener(monkeypatch):
    """A listener on a free loopback port, with service's client pointed at it and no proxy in between."""
    for variable in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):
        monkeypatch.delenv(variable, raising=False)
    OllamaEmbedHandler.requests = []
    server = ThreadingHTTPServer(('127.0.0.1', 0), OllamaEmbedHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(service, 'OLLAMA_HOST', f'http://127.0.0.1:{server.server_address[1]}')
    service.ollama_client.cache_clear()
    yield OllamaEmbedHandler.requests
    service.ollama_client.cache_clear()
    server.shutdown()
    server.server_close()


def test_embed_texts_sends_ollamas_request_and_returns_each_inputs_vector_in_order(ollama_listener):
    vectors = service.embed_texts(['a', 'b'])

    assert ollama_listener == [('/api/embed', {'model': service.OLLAMA_MODEL, 'input': ['a', 'b']})]
    assert vectors == [[1.0] * config.EMBEDDING_DIM, [2.0] * config.EMBEDDING_DIM]

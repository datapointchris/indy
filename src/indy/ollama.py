"""The one door to ollama. Every request indy makes to it goes through embed_texts."""

from functools import cache

import httpx2

from indy.config import EMBEDDING_DIM
from indy.config import OLLAMA_HOST
from indy.config import OLLAMA_MODEL

EMBED_TIMEOUT_SECONDS = 30.0

# How long ollama keeps the model loaded after a warm request. `indy watch` warms it more often
# than this, so the model stays resident while a watch runs.
WARM_KEEP_ALIVE = '10m'


class EmbeddingError(Exception):
    """ollama could not be reached, or did not return a vector the index can store."""


@cache
def ollama_client() -> httpx2.Client:
    """The one client every embedding goes through, so its TLS context and connection are set up once.

    Built on first use, because building it is slow and most commands embed nothing.
    """
    return httpx2.Client(timeout=EMBED_TIMEOUT_SECONDS)


def embed_texts(texts: list[str], keep_alive: str | None = None) -> list[list[float]]:
    """One vector for each of `texts`, in order, at the width the vector table stores.

    Every embedding indexing, `watch` and `search` make comes through here, and every way it
    can fail raises EmbeddingError. The request is guarded down to httpx2's base exception, so
    a stopped server reads as a sentence naming ollama rather than a transport traceback.
    A 200 says the request was served, not that it produced usable vectors: a short
    `embeddings` list would otherwise leave a text with no vector or another text's, and a
    model of another width would surface as a sqlite-vec dimension error on insert, and
    neither names the model. So the shape is checked here, and the failure is recorded against
    the file as `indy errors` shows it. `keep_alive`, when given, is how long ollama keeps the
    model loaded after answering.
    """
    body: dict[str, object] = {'model': OLLAMA_MODEL, 'input': texts}
    if keep_alive is not None:
        body['keep_alive'] = keep_alive
    try:
        response = ollama_client().post(f'{OLLAMA_HOST}/api/embed', json=body)
    except httpx2.HTTPError as exc:
        if isinstance(exc, (httpx2.ConnectError, httpx2.ConnectTimeout)):
            problem = f'Cannot reach ollama at {OLLAMA_HOST}'
        elif isinstance(exc, httpx2.TimeoutException):
            problem = f'ollama at {OLLAMA_HOST} did not answer within {EMBED_TIMEOUT_SECONDS:.0f}s'
        else:
            problem = f'The embed request to ollama at {OLLAMA_HOST} failed: {exc}'
        raise EmbeddingError(
            f'{problem}. Start it with `ollama serve`, or set ollama_host; `indy config show` prints the value in use.'
        ) from exc
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if response.status_code != 200:
        error = payload.get('error', response.text) if isinstance(payload, dict) else response.text
        raise EmbeddingError(f'ollama at {OLLAMA_HOST} refused to embed with {OLLAMA_MODEL} ({response.status_code}): {error}')
    vectors: list[list[float]] = (payload.get('embeddings') if isinstance(payload, dict) else None) or []
    if len(vectors) != len(texts):
        raise EmbeddingError(f'{OLLAMA_MODEL} returned {len(vectors)} embeddings for {len(texts)} texts')
    for vector in vectors:
        if len(vector) != EMBEDDING_DIM:
            raise EmbeddingError(f'{OLLAMA_MODEL} returned a {len(vector)}-dimension embedding, and the index stores {EMBEDDING_DIM}')
    return vectors


def warm_model() -> None:
    """Load the embedding model and keep it loaded past ollama's default idle unload.

    The request goes through embed_texts, so a server that refuses it raises EmbeddingError
    like any other embedding.
    """
    embed_texts(['warm'], keep_alive=WARM_KEEP_ALIVE)

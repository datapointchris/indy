"""The one door to ollama. Every request indy makes to it goes through embed_texts."""

import random
import time
from functools import cache

import httpx2

from indy.config import EMBEDDING_DIM
from indy.config import OLLAMA_HOST
from indy.config import OLLAMA_HOST_SOURCE
from indy.config import OLLAMA_MODEL

# One deadline for an embed request, across every attempt at it.
EMBED_TIMEOUT_SECONDS = 30.0

# How many times an embed request is tried before ollama is reported as giving no answer.
EMBED_ATTEMPTS = 3

# The longest wait between two attempts, whatever Retry-After asks.
RETRY_PAUSE_LIMIT_SECONDS = 20.0

# The answers that mean ollama is busy or behind a proxy that lost it, so the same request can
# pass a moment later. A 500 is ollama's own answer, such as an input longer than the model
# takes, and the same request would fail the same way.
RETRIED_STATUSES = frozenset({429, 502, 503, 504})

# The transport failures that mean no answer came, so the request can be tried again: a refused
# or timed-out connection, a reset, and an answer cut short.
RETRIED_TRANSPORT_ERRORS = (httpx2.TimeoutException, httpx2.NetworkError, httpx2.RemoteProtocolError)

# How long ollama keeps the model loaded after a warm request. `indy watch` warms it more often
# than this, so the model stays resident while a watch runs.
WARM_KEEP_ALIVE = '10m'


class EmbeddingError(Exception):
    """ollama could not be reached, or did not return a vector the index can store."""


class OllamaUnreachableError(EmbeddingError):
    """No answer came from ollama: never reached, timed out, or busy or failing on every attempt.

    It is the one embedding failure that the same command, run later, can get past. So the CLI
    exits 4 on it, and an index run stops on it rather than recording it against every file left.
    """


@cache
def ollama_client() -> httpx2.Client:
    """The one client every embedding goes through, so its TLS context and connection are set up once.

    Built on first use, because building it is slow and most commands embed nothing.
    """
    return httpx2.Client(timeout=EMBED_TIMEOUT_SECONDS)


def describe_host_source() -> str:
    """Where ollama_host came from, in the words a person would go and change."""
    if OLLAMA_HOST_SOURCE == 'default':
        return 'the default ollama_host'
    if OLLAMA_HOST_SOURCE.startswith('$'):
        return OLLAMA_HOST_SOURCE
    return f'ollama_host in {OLLAMA_HOST_SOURCE}'


def describe_transport_failure(exc: httpx2.HTTPError) -> str:
    if isinstance(exc, httpx2.ConnectTimeout):
        return 'connection timed out'
    if isinstance(exc, httpx2.ConnectError):
        return f'cannot connect ({exc})'
    if isinstance(exc, httpx2.TimeoutException):
        return f'no answer within {EMBED_TIMEOUT_SECONDS:.0f}s'
    return f'connection lost ({exc})'


def retry_pause_seconds(attempt: int, retry_after: str | None) -> float:
    """The wait after a failed attempt: the server's Retry-After, or else a random fraction of 2^(attempt-1) seconds.

    A random wait keeps several clients that failed together from all trying again together.
    """
    if retry_after is not None and retry_after.strip().isdigit():
        return min(float(retry_after), RETRY_PAUSE_LIMIT_SECONDS)
    return random.uniform(0, min(2 ** (attempt - 1), RETRY_PAUSE_LIMIT_SECONDS))


def post_embed(body: dict[str, object]) -> httpx2.Response:
    """ollama's answer to one embed request, trying again while no answer comes.

    An embed request changes nothing on the server, so trying it again cannot do anything twice.
    Raises OllamaUnreachableError once the attempts or the deadline run out.
    """
    deadline = time.monotonic() + EMBED_TIMEOUT_SECONDS
    attempt = 0
    while True:
        attempt += 1
        retry_after: str | None = None
        cause: Exception | None = None
        try:
            response = ollama_client().post(f'{OLLAMA_HOST}/api/embed', json=body, timeout=max(deadline - time.monotonic(), 0.001))
        except RETRIED_TRANSPORT_ERRORS as exc:
            failure, cause = describe_transport_failure(exc), exc
        except httpx2.HTTPError as exc:
            raise EmbeddingError(f'The embed request to ollama at {OLLAMA_HOST} failed: {exc}') from exc
        else:
            if response.status_code not in RETRIED_STATUSES:
                return response
            failure, cause = f'answered {response.status_code}', None
            retry_after = response.headers.get('Retry-After')
        remaining = deadline - time.monotonic()
        if attempt >= EMBED_ATTEMPTS or remaining <= 0:
            attempts = 'attempt' if attempt == 1 else 'attempts'
            raise OllamaUnreachableError(
                f'No answer from ollama at {OLLAMA_HOST} ({describe_host_source()}): {failure}, {attempt} {attempts}. '
                'Start it with `ollama serve`, or set ollama_host; `indy config show` prints the value in use.'
            ) from cause
        time.sleep(min(retry_pause_seconds(attempt, retry_after), remaining))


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
    response = post_embed(body)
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

"""Every read states how far behind the index is, so a miss cannot be read as an absence.

A flat "no symbol named X" is the same sentence whether X does not exist or was written
after the last scan, and the second is the common case: indexing is manual and a repo goes
days between runs. What is checked here is the horizon itself: which scans a read is dated
from, and that a miss carries it.
"""

import datetime as dt
import json

import pytest
from typer.testing import CliRunner

from indy import service
from indy import storage
from indy.main import indy_app

runner = CliRunner()

INSERT_CHUNK = (
    'INSERT INTO chunk (file_path, repo, language, symbol_name, symbol_type, module, text)'
    " VALUES (?, ?, 'python', ?, 'function', 'm', 'body')"
)


def ago(**delta) -> str:
    return (dt.datetime.now(dt.UTC) - dt.timedelta(**delta)).isoformat()


def add_run(conn, repo: str, finished_at: str, error: str | None = None) -> None:
    run_id = storage.start_index_run(conn, repo, finished_at)
    storage.finish_index_run(
        conn,
        run_id,
        {'finished_at': finished_at, 'files_scanned': 1, 'files_updated': 0, 'chunks_added': 0, 'error': error},
    )


@pytest.fixture
def index(tmp_path, monkeypatch):
    """An index holding one symbol, scanned 15 days ago in one repo and an hour ago in another."""
    monkeypatch.setattr(storage, 'DB_PATH', tmp_path / 'indy.db')
    monkeypatch.setattr(storage, 'WORKING_DB_PATH', tmp_path / 'indy.db.building')

    conn = storage.open_working_db()
    conn.execute(INSERT_CHUNK, ('~/stale/a.py', 'stale', 'outranks'))
    add_run(conn, 'stale', ago(days=15))
    add_run(conn, 'fresh', ago(hours=1))
    storage.commit_working_db(conn)
    return tmp_path


def test_the_oldest_scan_in_scope_is_the_one_reported():
    """The newest describes the last repo someone indexed and nothing about the rest of them."""
    summary = service.summarize_freshness({'stale': ago(days=15), 'fresh': ago(minutes=2)})

    assert summary is not None
    assert summary['repos'] == 2
    assert summary['oldest']['repo'] == 'stale'
    assert summary['newest']['repo'] == 'fresh'
    assert summary['oldest']['age_seconds'] > summary['newest']['age_seconds']


def test_a_scope_measures_only_the_repos_the_read_could_match(index):
    """`--repo fresh` cannot return a stale repo's rows, so it must not be charged its age."""
    summary = service.index_freshness(repo='fresh')

    assert summary is not None
    assert summary['repos'] == 1
    assert summary['oldest']['repo'] == 'fresh'


def test_nothing_scanned_reports_nothing():
    """A fresh install has no horizon to state, and inventing one would be the same lie."""
    assert service.summarize_freshness({}) is None


def test_an_errored_run_does_not_date_the_index(tmp_path, monkeypatch):
    """A run that blew up wrote nothing, so it cannot be what the content is dated from."""
    monkeypatch.setattr(storage, 'DB_PATH', tmp_path / 'indy.db')
    monkeypatch.setattr(storage, 'WORKING_DB_PATH', tmp_path / 'indy.db.building')

    conn = storage.open_working_db()
    clean = ago(days=10)
    add_run(conn, 'r', clean)
    add_run(conn, 'r', ago(minutes=1), error='ollama refused the connection')
    storage.commit_working_db(conn)

    read = storage.get_read_db()
    try:
        assert storage.get_last_scans(read) == {'r': clean}
    finally:
        read.close()


def test_repos_dates_a_repo_by_its_last_clean_scan_not_its_newest_changed_file(tmp_path, monkeypatch):
    """A scan that found nothing changed still makes the repo current, as the freshness line says."""
    monkeypatch.setattr(storage, 'DB_PATH', tmp_path / 'indy.db')
    monkeypatch.setattr(storage, 'WORKING_DB_PATH', tmp_path / 'indy.db.building')

    conn = storage.open_working_db()
    file_row = {'repo': 'r', 'file_path': '~/r/a.py', 'language': 'python', 'mtime': 0.0, 'content_hash': 'h', 'chunk_count': 1}
    storage.upsert_indexed_file(conn, {**file_row, 'indexed_at': ago(days=10), 'status': 'ok', 'extractor_version': 1})
    scanned = ago(minutes=1)
    add_run(conn, 'r', scanned)
    storage.commit_working_db(conn)

    payload = json.loads(runner.invoke(indy_app, ['repos', '--json']).stdout)
    assert [repo['last_indexed'] for repo in payload['repos']] == [scanned]


def test_json_carries_the_freshness_an_agent_would_otherwise_have_to_ask_for(index):
    """Agents shell out with --json and never see the printed caveat."""
    result = runner.invoke(indy_app, ['symbol', 'written_today', '--json'])

    payload = json.loads(result.stdout)
    assert payload['results'] == []
    assert payload['freshness']['oldest']['repo'] == 'stale'
    assert payload['freshness']['oldest']['age_seconds'] > 14 * 86400
    assert payload['freshness']['overlay'] is None

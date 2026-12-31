"""Guards on the two properties that make the index safe to replicate, and on the deletes.

Both properties failed silently before: searching wrote to the database, and a run rewrote
the file in place while a syncer was reading it. Neither reported anything — the index just
decayed. The deletes are here because they are writes, so they owe the same guarantees.
"""

import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from indy import config
from indy import service
from indy import storage
from indy.main import indy_app

INSERT_FILE = (
    'INSERT INTO indexed_file (repo, file_path, language, mtime, content_hash, chunk_count, indexed_at, status)'
    " VALUES ('r', ?, NULL, 1.0, 'h', 1, '2026-01-01', ?)"
)


def add_file(conn, path, status='ok'):
    conn.execute(INSERT_FILE, (path, status))


@pytest.fixture
def indy_dir(tmp_path, monkeypatch):
    """Point both modules at a temporary index, and return its directory."""
    monkeypatch.setattr(storage, 'DB_PATH', tmp_path / 'indy.db')
    monkeypatch.setattr(storage, 'WORKING_DB_PATH', tmp_path / 'indy.db.building')
    return tmp_path


@pytest.fixture
def existing_index(indy_dir):
    """An index with one file already in it."""
    conn = storage.open_working_db()
    add_file(conn, '~/r/a.py')
    storage.commit_working_db(conn)
    return indy_dir


def test_a_run_never_writes_the_index_in_place(existing_index):
    """The file a syncer carries must not change until the run is finished."""
    before = (existing_index / 'indy.db').read_bytes()

    conn = storage.open_working_db()
    add_file(conn, '~/r/b.py')
    conn.commit()
    assert (existing_index / 'indy.db').read_bytes() == before

    storage.commit_working_db(conn)
    assert (existing_index / 'indy.db').read_bytes() != before


def test_a_finished_index_stands_alone(existing_index):
    """Delete journal mode, no sidecars: a copy of this one file is the whole index."""
    assert sorted(p.name for p in existing_index.iterdir()) == ['indy.db']

    check = sqlite3.connect(f'file:{existing_index / "indy.db"}?mode=ro', uri=True)
    assert check.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    assert check.execute('PRAGMA journal_mode').fetchone()[0] == 'delete'
    check.close()


def add_indexed_file(conn, repo, path):
    """One file with everything a label owns hanging off it: chunk, vector, reference, run."""
    conn.execute(
        'INSERT INTO indexed_file (repo, file_path, language, mtime, content_hash, chunk_count, indexed_at, status)'
        " VALUES (?, ?, 'python', 1.0, 'h', 1, '2026-01-01', 'ok')",
        (repo, path),
    )
    chunk_id = storage.insert_chunk(
        conn,
        {
            'file_path': path,
            'repo': repo,
            'language': 'python',
            'symbol_name': None,
            'symbol_type': None,
            'module': None,
            'text': 'body',
        },
    )
    storage.insert_chunk_embedding(conn, chunk_id, [0.1] * config.EMBEDDING_DIM)
    conn.execute(
        'INSERT INTO symbol_reference (source_file, source_symbol, target_symbol, target_module, ref_type)'
        " VALUES (?, 'caller', 'callee', NULL, 'call')",
        (path,),
    )
    conn.execute("INSERT INTO index_run (repo, started_at) VALUES (?, '2026-01-01')", (repo,))
    return chunk_id


def test_forgetting_a_label_takes_every_table_with_it(indy_dir):
    """A renamed target leaves its old label behind, and re-indexing cannot clear it.

    Re-indexing skips a file whose content_hash is unchanged, so the row keeps the label
    it was first indexed under however many runs go past.
    """
    conn = storage.open_working_db()
    stale_chunk = add_indexed_file(conn, 'writing-drafts', '~/writing/drafts/a.md')
    add_indexed_file(conn, 'writing', '~/writing/b.md')
    storage.commit_working_db(conn)

    assert service.forget_repo('writing-drafts') == {'files': 1, 'chunks': 1, 'runs': 1}

    read = storage.get_read_db()
    assert read.execute('SELECT COUNT(*) FROM indexed_file WHERE repo = ?', ('writing-drafts',)).fetchone()[0] == 0
    assert read.execute('SELECT COUNT(*) FROM chunk WHERE repo = ?', ('writing-drafts',)).fetchone()[0] == 0
    assert read.execute('SELECT COUNT(*) FROM index_run WHERE repo = ?', ('writing-drafts',)).fetchone()[0] == 0
    assert read.execute('SELECT COUNT(*) FROM symbol_reference WHERE source_file = ?', ('~/writing/drafts/a.md',)).fetchone()[0] == 0
    assert read.execute('SELECT COUNT(*) FROM vec_chunks WHERE rowid = ?', (stale_chunk,)).fetchone()[0] == 0
    read.close()


def test_forgetting_one_label_leaves_its_neighbour_whole(indy_dir):
    """The two labels share a path prefix, which is how the stale one arose in the first place."""
    conn = storage.open_working_db()
    add_indexed_file(conn, 'writing-drafts', '~/writing/drafts/a.md')
    kept_chunk = add_indexed_file(conn, 'writing', '~/writing/b.md')
    storage.commit_working_db(conn)

    service.forget_repo('writing-drafts')

    read = storage.get_read_db()
    assert read.execute('SELECT COUNT(*) FROM indexed_file WHERE repo = ?', ('writing',)).fetchone()[0] == 1
    assert read.execute('SELECT COUNT(*) FROM chunk WHERE repo = ?', ('writing',)).fetchone()[0] == 1
    assert read.execute('SELECT COUNT(*) FROM index_run WHERE repo = ?', ('writing',)).fetchone()[0] == 1
    assert read.execute('SELECT COUNT(*) FROM symbol_reference WHERE source_file = ?', ('~/writing/b.md',)).fetchone()[0] == 1
    assert read.execute('SELECT COUNT(*) FROM vec_chunks WHERE rowid = ?', (kept_chunk,)).fetchone()[0] == 1
    read.close()


def test_forgetting_swaps_a_whole_index_in(indy_dir):
    """It is a write, so it owes the same guarantee every other write does."""
    conn = storage.open_working_db()
    add_indexed_file(conn, 'gone', '~/gone/a.md')
    storage.commit_working_db(conn)

    service.forget_repo('gone')

    assert sorted(p.name for p in indy_dir.iterdir()) == ['indy.db']


def test_a_read_connection_cannot_write(existing_index):
    """The passive checkpoint on close is a write, and it is what made peers diverge."""
    conn = storage.get_read_db()
    with pytest.raises(sqlite3.OperationalError) as refused:
        add_file(conn, '~/r/b.py')
    conn.close()
    assert refused.value.sqlite_errorcode == sqlite3.SQLITE_READONLY


def test_reading_leaves_the_index_untouched(existing_index):
    """A replicated index must come back byte-identical after being searched."""
    before = (existing_index / 'indy.db').read_bytes()

    conn = storage.get_read_db()
    assert conn.execute('SELECT COUNT(*) FROM indexed_file').fetchone()[0] == 1
    conn.close()

    assert (existing_index / 'indy.db').read_bytes() == before
    assert sorted(p.name for p in existing_index.iterdir()) == ['indy.db']


def test_a_read_while_the_overlay_is_still_being_created_reads_the_base_alone(existing_index):
    """`indy watch` creates the overlay file before its tables, and a search can land between."""
    storage.overlay_path().parent.mkdir(parents=True, exist_ok=True)
    tableless = sqlite3.connect(storage.overlay_path())
    tableless.execute('PRAGMA journal_mode=WAL')
    tableless.close()

    conn = storage.get_read_db()
    assert not storage.has_overlay(conn)
    assert conn.execute('SELECT COUNT(*) FROM indexed_file').fetchone()[0] == 1
    conn.close()


def test_an_interrupted_run_keeps_what_it_embedded(existing_index):
    """Ctrl-C is how a multi-hour index gets stopped, not a failure.

    Discarding the working copy on interrupt loses the whole run — including its index_run
    rows, so it leaves no trace it ever happened, and the next run offers to re-embed
    everything. Every file is committed as it goes, so the copy is a complete database and
    swapping it in is the correct answer.
    """
    with pytest.raises(KeyboardInterrupt), service.index_session() as session:
        add_file(session._conn, '~/r/b.py')
        session._conn.commit()
        raise KeyboardInterrupt

    read = storage.get_read_db()
    paths = {row['file_path'] for row in read.execute('SELECT file_path FROM indexed_file')}
    read.close()
    assert paths == {'~/r/a.py', '~/r/b.py'}
    assert sorted(p.name for p in existing_index.iterdir()) == ['indy.db']


def test_a_failed_run_leaves_the_index_as_it_was(existing_index):
    before = (existing_index / 'indy.db').read_bytes()

    with pytest.raises(RuntimeError), service.index_session():
        raise RuntimeError('embedding failed')

    assert (existing_index / 'indy.db').read_bytes() == before
    assert sorted(p.name for p in existing_index.iterdir()) == ['indy.db']


def test_a_killed_run_does_not_poison_the_next_one(existing_index):
    """A working copy left by a killed run is rebuilt from the index, not resumed."""
    stale = existing_index / 'indy.db.building'
    stale.write_bytes(b'not a database at all')

    conn = storage.open_working_db()
    assert conn.execute('SELECT COUNT(*) FROM indexed_file').fetchone()[0] == 1
    storage.commit_working_db(conn)


def test_the_working_copy_carries_the_previous_index_forward(existing_index):
    """Incremental indexing depends on the manifest surviving the copy."""
    conn = storage.open_working_db()
    add_file(conn, '~/r/b.py')
    storage.commit_working_db(conn)

    read = storage.get_read_db()
    assert read.execute('SELECT COUNT(*) FROM indexed_file').fetchone()[0] == 2
    read.close()


def test_upgrading_from_a_wal_mode_index_leaves_no_sidecars(indy_dir):
    """The state every machine is in before the first run of this version.

    A -wal is read as the live tail of whatever database sits beside it. While it belongs to
    that database that is correct and the seed copy must read through it — but once the
    finished copy is renamed over the top, the same file describes a database that no longer
    exists, and a search answers out of it with no error anywhere.
    """
    legacy = sqlite3.connect(indy_dir / 'indy.db')
    legacy.execute('PRAGMA journal_mode=WAL')
    legacy.execute(
        'CREATE TABLE indexed_file (id INTEGER PRIMARY KEY, repo TEXT, file_path TEXT UNIQUE,'
        ' language TEXT, mtime REAL, content_hash TEXT, chunk_count INTEGER, indexed_at TEXT, status TEXT)'
    )
    add_file(legacy, '~/r/a.py')
    legacy.commit()
    # Left open on purpose: closing the last connection checkpoints the WAL away, and the
    # sidecars still being there is the state under test.
    assert (indy_dir / 'indy.db-wal').exists()

    conn = storage.open_working_db()
    add_file(conn, '~/r/b.py')
    storage.commit_working_db(conn)

    assert sorted(p.name for p in indy_dir.iterdir()) == ['indy.db']

    read = storage.get_read_db()
    paths = {row['file_path'] for row in read.execute('SELECT file_path FROM indexed_file')}
    read.close()
    assert paths == {'~/r/a.py', '~/r/b.py'}


def test_a_first_run_builds_an_index_from_nothing(indy_dir):
    conn = storage.open_working_db()
    add_file(conn, '~/r/a.py')
    storage.commit_working_db(conn)
    assert (indy_dir / 'indy.db').exists()


def test_a_read_never_creates_a_database(indy_dir):
    """An empty database conjured by a search would answer every query with nothing, and on
    a machine waiting for a peer's copy it would be a second file for the syncer to fight."""
    with pytest.raises(storage.IndexNotFoundError):
        storage.get_read_db()
    assert not (indy_dir / 'indy.db').exists()


def test_clearing_errors_swaps_a_new_index_in(existing_index):
    conn = storage.open_working_db()
    add_file(conn, '~/r/bad.py', status='error: boom')
    storage.commit_working_db(conn)

    assert service.clear_errors() == 1

    read = storage.get_read_db()
    assert read.execute("SELECT COUNT(*) FROM indexed_file WHERE status != 'ok'").fetchone()[0] == 0
    read.close()
    assert sorted(p.name for p in existing_index.iterdir()) == ['indy.db']


@pytest.fixture
def stub_embedding(monkeypatch):
    """Indexing without ollama. What the vector holds is irrelevant to which rows survive."""
    monkeypatch.setattr(service, 'embed_texts', lambda texts: [[0.1] * config.EMBEDDING_DIM for _ in texts])


def index_once(root, label='r', on_progress=None):
    conn = storage.open_working_db()
    result = service.index_into(conn, root, label, on_progress=on_progress)
    storage.commit_working_db(conn)
    return result


def make_repo(tmp_path, **files):
    root = tmp_path / 'repo'
    root.mkdir()
    for name, body in files.items():
        (root / name).write_text(body)
    return root


def indexed_paths():
    read = storage.get_read_db()
    try:
        return {row['file_path'] for row in read.execute('SELECT file_path FROM indexed_file')}
    finally:
        read.close()


def test_a_deleted_file_leaves_the_index_on_the_next_run(indy_dir, tmp_path, stub_embedding):
    """Nothing revisits a path that stopped existing, so its rows survived every later run."""
    root = make_repo(tmp_path, **{'kept.md': '# Kept\n\nStays put.\n', 'gone.md': '# Gone\n\nAbout to go.\n'})
    index_once(root)

    (root / 'gone.md').unlink()
    result = index_once(root)

    assert result['files_pruned'] == 1
    assert {Path(p).name for p in indexed_paths()} == {'kept.md'}

    read = storage.get_read_db()
    chunk_paths = {row[0] for row in read.execute('SELECT DISTINCT file_path FROM chunk')}
    read.close()
    assert {Path(p).name for p in chunk_paths} == {'kept.md'}


def test_a_reindex_counts_progress_against_the_changed_files(indy_dir, tmp_path, stub_embedding):
    """On a re-index nearly every file is scanned and nearly none re-embedded, so progress
    counted against the file list would sit near done while the slow work was still ahead."""
    root = make_repo(tmp_path, **{'a.md': '# A\n\nOne.\n', 'b.md': '# B\n\nTwo.\n', 'c.md': '# C\n\nThree.\n'})
    index_once(root)

    (root / 'b.md').write_text('# B\n\nChanged.\n')
    ticks: list[service.IndexProgress] = []
    index_once(root, on_progress=ticks.append)

    last = ticks[-1]
    assert (last.scanned, last.total, last.to_update, last.updated) == (3, 3, 1, 1)


def test_an_index_that_could_not_embed_a_file_exits_1_and_keeps_the_rest(indy_dir, tmp_path, monkeypatch):
    """The exit status is all a scheduler reads, so a run that lost files must not look clean.
    A changed file that fails to embed keeps its last good chunks searchable."""

    def embed_texts(texts):
        if any('unembeddable' in text for text in texts):
            raise service.EmbeddingError('refused')
        return [[0.1] * config.EMBEDDING_DIM for _ in texts]

    def chunked_files():
        read = storage.get_read_db()
        try:
            return {Path(row[0]).name for row in read.execute('SELECT DISTINCT file_path FROM chunk')}
        finally:
            read.close()

    monkeypatch.setattr(service, 'embed_texts', embed_texts)
    root = make_repo(tmp_path, **{'a.md': '# A\n\nOne.\n', 'b.md': '# B\n\nTwo.\n'})
    assert CliRunner().invoke(indy_app, ['index', '--path', str(root)]).exit_code == 0

    (root / 'b.md').write_text('# B\n\nunembeddable\n')
    assert CliRunner().invoke(indy_app, ['index', '--path', str(root)]).exit_code == 1
    assert [Path(row['file_path']).name for row in service.get_status()['error_file_details']] == ['b.md']
    assert service.get_status()['total_files'] == 1
    assert chunked_files() == {'a.md', 'b.md'}

    (root / 'b.md').write_text('# B\n\nThree.\n')
    assert CliRunner().invoke(indy_app, ['index', '--path', str(root)]).exit_code == 0


def test_an_index_stops_when_ollama_stops_answering_and_keeps_what_it_embedded(indy_dir, tmp_path, monkeypatch):
    """Every file left would fail the same way, so none is recorded as an error and the run ends."""
    calls = []

    def embed_texts(texts):
        calls.append(texts)
        if len(calls) > 1:
            raise service.OllamaUnreachableError('no answer')
        return [[0.1] * config.EMBEDDING_DIM for _ in texts]

    monkeypatch.setattr(service, 'embed_texts', embed_texts)
    root = make_repo(tmp_path, **{'a.md': '# A\n\nOne.\n', 'b.md': '# B\n\nTwo.\n', 'c.md': '# C\n\nThree.\n'})
    result = CliRunner().invoke(indy_app, ['index', '--path', str(root)])

    assert isinstance(result.exception, service.OllamaUnreachableError)
    assert len(calls) == 2
    assert service.get_status()['error_file_details'] == []
    assert service.get_status()['total_files'] == 1


def test_a_file_emptied_since_the_last_run_loses_its_chunks(indy_dir, tmp_path, stub_embedding):
    """An empty file chunks to nothing, and skipping it would leave its old chunks searchable."""
    root = make_repo(tmp_path, **{'emptied.py': 'def old():\n    return 1\n'})
    index_once(root)

    (root / 'emptied.py').write_text('')
    index_once(root)
    second = index_once(root)

    assert service.search_symbol('old') == []
    assert {Path(p).name for p in indexed_paths()} == {'emptied.py'}
    assert second['files_updated'] == 0


def test_a_walk_that_finds_nothing_never_empties_the_label(indy_dir, tmp_path, monkeypatch, stub_embedding):
    """A moved root and a failed `git ls-files` both look like this, and both are far likelier
    than a target whose every file was deleted. Leaving ghosts is the safe direction; a label
    that really did go is what `indy forget` is for."""
    root = make_repo(tmp_path, **{'a.md': '# A\n\nSome prose.\n'})
    index_once(root)

    monkeypatch.setattr(service, 'collect_indexable_files', lambda *args, **kwargs: [])
    result = index_once(root)

    assert result['files_pruned'] == 0
    assert {Path(p).name for p in indexed_paths()} == {'a.md'}


def test_pruning_only_touches_the_root_that_was_walked(indy_dir, tmp_path):
    """`index --path` names a target after its directory, so one label can have two roots.
    A run that walked one of them must not delete the other's rows."""
    conn = storage.open_working_db()
    add_indexed_file(conn, 'shared', str(tmp_path / 'a' / 'x.md'))
    add_indexed_file(conn, 'shared', str(tmp_path / 'b' / 'y.md'))
    storage.commit_working_db(conn)

    conn = storage.open_working_db()
    assert service.prune_missing_files(conn, 'shared', tmp_path / 'a') == 1
    storage.commit_working_db(conn)

    assert {Path(p).name for p in indexed_paths()} == {'y.md'}


def test_a_file_the_walk_never_reaches_is_not_pruned(indy_dir, tmp_path, stub_embedding):
    """Absence from the walk is not absence from disk, and pruning on the first deletes
    live content. Path.walk does not follow a symlink, so a symlinked subtree indexed
    while it was a real directory vanishes on the next run.
    """
    root = make_repo(tmp_path, **{'a.md': '# A\n\nSome prose.\n'})
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    (elsewhere / 'linked.md').write_text('# Linked\n\nReal file, behind a symlink.\n')
    index_once(root)

    conn = storage.open_working_db()
    add_indexed_file(conn, 'r', str(root / 'sub' / 'linked.md'))
    storage.commit_working_db(conn)
    (root / 'sub').symlink_to(elsewhere)

    result = index_once(root)

    assert result['files_pruned'] == 0
    assert {Path(p).name for p in indexed_paths()} == {'a.md', 'linked.md'}


def test_a_suffix_less_file_is_indexed_by_its_name_or_its_shebang(tmp_path):
    root = make_repo(
        tmp_path,
        **{
            'deploy': '#!/usr/bin/env bash\necho deploy\n',
            'Dockerfile': 'FROM debian\n',
            'serve': '#!/usr/bin/env node\nconsole.log(1)\n',
            'LICENSE': 'MIT License\n',
            'main.tf': 'resource "null_resource" "x" {}\n',
            '.terraform.lock.hcl': 'provider "registry.terraform.io/hashicorp/null" {}\n',
        },
    )
    assert {path.name for path in service.collect_indexable_files(root)} == {'deploy', 'Dockerfile', 'main.tf'}


def test_a_file_over_the_size_cap_or_of_a_kind_indy_does_not_read_is_left_out(tmp_path):
    root = make_repo(tmp_path, **{'notes.md': '# notes\n'})
    (root / 'at-cap.md').write_text('x' * config.MAX_FILE_SIZE_BYTES)
    (root / 'over-cap.md').write_text('x' * (config.MAX_FILE_SIZE_BYTES + 1))
    (root / 'logo.png').write_bytes(b'\x89PNG\r\n\x1a\n' + bytes(64))
    (root / 'a.out').write_bytes(b'\x7fELF\x02\x01\x01' + bytes(64))
    (root / 'server').write_bytes(b'\x7fELF\x02\x01\x01' + bytes(64))

    assert {path.name for path in service.collect_indexable_files(root)} == {'notes.md', 'at-cap.md'}


def test_a_dangling_symlink_is_skipped_rather_than_ending_the_walk(tmp_path):
    root = make_repo(tmp_path, **{'notes.md': '# notes\n'})
    (root / 'gone.json').symlink_to(tmp_path / 'removed.json')

    assert {path.name for path in service.collect_indexable_files(root)} == {'notes.md'}

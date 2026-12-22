"""The machine contract: what a caller shelling out to indy can rely on."""

import ast
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from indy import main
from indy import service
from indy.main import indy_app
from indy.repos import IndexTarget
from indy.repos import TargetKind

runner = CliRunner()


def test_the_cli_reaches_the_index_only_through_service():
    """service is the API: main may not import storage, by any spelling of the import."""
    tree = ast.parse(Path(main.__file__).read_text())
    imported = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            imported += [f'{node.module}.{alias.name}' for alias in node.names]
    assert 'indy.service' in imported
    assert [name for name in imported if name.startswith('indy.storage')] == []


def test_version_is_one_line_naming_the_tool_and_exits_clean():
    """The question every CLI here answers the same way, so a script can ask it."""
    result = runner.invoke(indy_app, ['--version'])
    assert result.exit_code == 0
    assert result.stdout.startswith('indy ')
    assert len(result.stdout.strip().splitlines()) == 1


def test_no_input_is_accepted_ahead_of_any_command():
    """A caller passing --no-input to every tool it runs gets the command, not a usage error."""
    result = runner.invoke(indy_app, ['--no-input', 'config', 'show', '--json'])
    assert result.exit_code == 0


def test_bare_invocation_shows_help_rather_than_doing_anything():
    """Help on stdout and exit 2 — incomplete command, not a failed one."""
    result = runner.invoke(indy_app, [])
    assert result.exit_code == 2
    assert 'search' in result.output


def test_config_is_a_namespace_and_show_is_the_read():
    bare = runner.invoke(indy_app, ['config'])
    assert bare.exit_code == 2
    assert 'show' in bare.output

    shown = runner.invoke(indy_app, ['config', 'show', '--json'])
    assert shown.exit_code == 0
    assert '"settings"' in shown.stdout


@pytest.mark.parametrize(
    ('args', 'expected'),
    [
        (['errors', '--json'], {'error_file_details': []}),
        (['stats', '--json'], {'repos': []}),
        (['stats', 'notes', '--json'], {'repo': 'notes', 'scans': []}),
    ],
)
def test_an_empty_read_is_an_empty_array_at_exit_zero(monkeypatch, args, expected):
    """A script writes one filter for every result, so nothing found is `[]`, never null or a failure."""
    monkeypatch.setattr(service, 'get_status', lambda: {'error_file_details': []})
    monkeypatch.setattr(service, 'list_repos', lambda: [])
    monkeypatch.setattr(service, 'repo_scan_history', lambda repo: [])
    monkeypatch.setattr(main, 'get_target_by_name', lambda name: IndexTarget(name=name, path=Path('/nowhere'), kind=TargetKind.OWNED))

    result = runner.invoke(indy_app, args)

    assert result.exit_code == 0
    assert json.loads(result.stdout) == expected


def test_forgetting_an_unknown_label_is_a_usage_error(monkeypatch):
    """Exit 2, so a typo is distinguishable from a label that was there and failed to go."""
    monkeypatch.setattr(service, 'indexed_repo_names', lambda: ['notes'])

    result = runner.invoke(indy_app, ['forget', 'nope'])

    assert result.exit_code == 2
    assert 'indy repos' in result.output


def test_an_unknown_label_never_reaches_the_index(monkeypatch):
    """The check is ahead of the session on purpose: a snapshot of the whole database is the
    cost of opening one, and a typo should not pay it."""
    monkeypatch.setattr(service, 'indexed_repo_names', lambda: ['notes'])
    monkeypatch.setattr(service, 'forget_repo', lambda *a, **k: pytest.fail('opened a session for a typo'))

    assert runner.invoke(indy_app, ['forget', 'nope']).exit_code == 2


def test_a_directory_the_registry_covers_is_answered_with_its_name(tmp_path, monkeypatch):
    """`indy index ~/repo` names the problem; the fix is the label the registry gave it."""
    monkeypatch.setattr(main, 'all_index_targets', lambda: [IndexTarget(name='websites', path=tmp_path, kind=TargetKind.OWNED)])
    monkeypatch.setattr(main, 'get_target_by_name', lambda name: None)

    result = runner.invoke(indy_app, ['index', str(tmp_path)])

    assert result.exit_code == 2
    assert 'indy index websites' in result.output


def test_a_directory_no_registry_covers_is_answered_with_the_flag(tmp_path, monkeypatch):
    """Nothing owns it, so the argument was right and the form was wrong."""
    monkeypatch.setattr(main, 'all_index_targets', lambda: [])
    monkeypatch.setattr(main, 'get_target_by_name', lambda name: None)

    result = runner.invoke(indy_app, ['index', str(tmp_path)])

    assert result.exit_code == 2
    assert '--path' in result.output


def test_an_index_with_nothing_to_index_fails_without_opening_a_session(monkeypatch):
    """A new install with no registry has no targets, and finishing clean would read as indexed."""
    monkeypatch.setattr(main, 'all_index_targets', lambda: [])
    monkeypatch.setattr(service, 'index_session', lambda *a, **k: pytest.fail('opened a session with no targets'))

    assert runner.invoke(indy_app, ['index']).exit_code == 1


def test_a_watch_with_nothing_to_watch_fails_without_starting(monkeypatch):
    """An exemplar clone is a target no watch covers, so a registry holding only those leaves nothing to watch."""
    exemplar = IndexTarget(name='owner/clone', path=Path('/nowhere'), kind=TargetKind.EXEMPLAR)
    monkeypatch.setattr(service, 'all_index_targets', lambda: [exemplar])
    monkeypatch.setattr(service, 'watch', lambda *a, **k: pytest.fail('started a watch over no roots'))

    assert runner.invoke(indy_app, ['watch']).exit_code == 1


def test_update_on_an_install_uv_does_not_manage_fails_before_the_updater(monkeypatch):
    """The updater's own refusal names a bare `uv tool install indy`, which installs another project."""

    def not_installed(tool):
        raise main.NotInstalledError(f'{tool} is not installed as a uv tool')

    monkeypatch.setattr(main, 'read_installation', not_installed)
    monkeypatch.setattr(main, 'run_update', lambda *a, **k: pytest.fail('reached the updater'))

    assert runner.invoke(indy_app, ['update', '--check']).exit_code == 1


def test_a_name_that_is_not_a_directory_still_gets_the_near_misses(monkeypatch):
    """A typo is not a path, and the advice for one must not crowd out the other."""
    monkeypatch.setattr(main, 'all_index_targets', lambda: [IndexTarget(name='websites', path=Path('/nowhere'), kind=TargetKind.OWNED)])
    monkeypatch.setattr(main, 'get_target_by_name', lambda name: None)

    result = runner.invoke(indy_app, ['index', 'website'])

    assert result.exit_code == 2
    assert 'did you mean' in result.output
    assert '--path' not in result.output

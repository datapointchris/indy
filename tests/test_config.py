from pathlib import Path

import pytest

from indy import config


def test_defaults_name_no_path_outside_indys_own_dirs(monkeypatch):
    """A default that names someone's directory layout is the bug this guards.

    Resolved with an empty config and no environment, which is what "default" means —
    asserting on the module constants instead would just re-read whatever config file
    the machine running the tests happens to have.
    """
    for setting in config.SETTINGS.values():
        monkeypatch.delenv(setting.env_var, raising=False)

    assert config.resolve_setting('data_dir', {}) == (str(config.DATA_HOME / 'indy'), 'default')
    assert config.resolve_path('repos_registry', {}).parent == config.CONFIG_DIR
    assert config.resolve_path('exemplar_registry', {}).parent == config.CONFIG_DIR


def test_config_file_supplies_a_path(monkeypatch):
    monkeypatch.delenv('INDY_REPOS_REGISTRY', raising=False)
    resolved = config.resolve_setting('repos_registry', {'repos_registry': '~/shared/repos.json'})
    assert resolved == (str(Path.home() / 'shared' / 'repos.json'), str(config.CONFIG_PATH))


def test_env_var_beats_the_config_file(tmp_path, monkeypatch):
    monkeypatch.setenv('INDY_REPOS_REGISTRY', str(tmp_path / 'from-env.json'))
    resolved = config.resolve_setting('repos_registry', {'repos_registry': '~/from-config.json'})
    assert resolved == (str(tmp_path / 'from-env.json'), '$INDY_REPOS_REGISTRY')


def test_extra_paths_default_to_none(monkeypatch):
    """Which loose directories are worth indexing is a property of the machine."""
    monkeypatch.delenv('INDY_EXTRA_PATHS', raising=False)
    assert config.resolve_extra_paths({}) == ([], 'default')


def test_extra_paths_come_from_the_config_file(monkeypatch):
    monkeypatch.delenv('INDY_EXTRA_PATHS', raising=False)
    entries = [{'name': 'writing', 'path': '~/writing'}]
    assert config.resolve_extra_paths({'extra_paths': entries}) == (entries, str(config.CONFIG_PATH))


def test_extra_paths_env_var_takes_json(monkeypatch):
    monkeypatch.setenv('INDY_EXTRA_PATHS', '[{"name": "scratch", "path": "/tmp/scratch"}]')
    assert config.resolve_extra_paths({'extra_paths': [{'name': 'writing', 'path': '~/writing'}]}) == (
        [{'name': 'scratch', 'path': '/tmp/scratch'}],
        '$INDY_EXTRA_PATHS',
    )


def test_a_setting_written_inside_an_extra_paths_entry_is_refused(monkeypatch):
    """TOML puts a key written below `[[extra_paths]]` inside that table, where it would drop in silence."""
    monkeypatch.delenv('INDY_EXTRA_PATHS', raising=False)
    with pytest.raises(config.ConfigError):
        config.resolve_extra_paths({'extra_paths': [{'name': 'writing', 'path': '~/writing', 'ollama_model': 'm'}]})


def test_missing_config_file_is_not_fatal(tmp_path):
    assert config.load_user_config(tmp_path / 'absent.toml') == {}


def test_a_key_indy_does_not_read_is_refused(tmp_path):
    """A key left under an old name would otherwise drop in silence, leaving its setting on
    the default, which is indistinguishable from a machine that never declared it."""
    config_file = tmp_path / 'config.toml'
    config_file.write_text('exemplar_repos_file = "~/registries/exemplar-repos.json"\n')
    with pytest.raises(config.ConfigError) as exc:
        config.load_user_config(config_file)
    assert 'exemplar_repos_file' in str(exc.value)

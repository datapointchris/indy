"""Constants, XDG base directories, and the user's config file.

Every path indy reads or writes resolves the same way, or is derived from one that does: an
environment variable, then a key in config.toml, then a tool-owned default. No default names
a directory outside indy's own XDG dirs — where a repo registry lives, or which loose
directories are worth indexing, is a property of the machine and belongs in config.toml.

Three rungs, and no path indy resolves is named by a variable indy does not own. A variable
shared by every tool would be set in a shell profile, and a process that sources no profile
never sees it, so it would be empty in exactly the unattended runs that most need the
setting. config.toml is already the machine layer.

OLLAMA_HOST and OLLAMA_MODEL are the unprefixed variables indy reads. ollama itself publishes
them, so reading them is interoperating with the service, not accepting a path from somewhere
indy cannot see.
"""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def xdg_base(env_var: str, *fallback: str) -> Path:
    override = os.environ.get(env_var)
    return Path(override).expanduser() if override else Path.home().joinpath(*fallback)


CONFIG_HOME = xdg_base('XDG_CONFIG_HOME', '.config')
DATA_HOME = xdg_base('XDG_DATA_HOME', '.local', 'share')
CACHE_HOME = xdg_base('XDG_CACHE_HOME', '.cache')

CONFIG_DIR = CONFIG_HOME / 'indy'
CONFIG_PATH = CONFIG_DIR / 'config.toml'


@dataclass(frozen=True)
class Setting:
    """A setting's environment variable, and the value a machine that sets nothing gets.

    A Path default makes it a path setting, whose value is expanded and checked for existence.
    """

    env_var: str
    default: Path | str


# Every setting indy resolves, by its config.toml key. Declared ahead of load_user_config,
# because the settings resolve at import and the key check has to run before the first does.
SETTINGS: dict[str, Setting] = {
    # The index is derived state — rebuildable from its sources, and per-machine unless
    # something deliberately shares it. `data_dir` is how a setup that would rather index
    # once and search everywhere puts it in a synced tree instead.
    'data_dir': Setting('INDY_DIR', DATA_HOME / 'indy'),
    # Registry locations default to indy-owned paths. Sharing one registry with other tools
    # is an arrangement between those tools, so it belongs in config.toml on the machines
    # that have such a file — never in the default, which every machine inherits.
    'repos_registry': Setting('INDY_REPOS_REGISTRY', CONFIG_DIR / 'repos.json'),
    'exemplar_registry': Setting('INDY_EXEMPLAR_REGISTRY', CONFIG_DIR / 'exemplar-repos.json'),
    'ollama_host': Setting('OLLAMA_HOST', 'http://localhost:11434'),
    'ollama_model': Setting('OLLAMA_MODEL', 'nomic-embed-text'),
}

# The [[extra_paths]] tables, which resolve_extra_paths reads rather than a Setting.
EXTRA_PATHS_KEY = 'extra_paths'
# The keys each of those tables takes.
EXTRA_PATH_KEYS = ('name', 'path')

KNOWN_KEYS = frozenset(SETTINGS) | {EXTRA_PATHS_KEY}


class ConfigError(Exception):
    """A config.toml that exists and cannot be honoured."""


def load_user_config(path: Path | None = None) -> dict[str, Any]:
    """Parse config.toml, tolerating its absence — indy runs on defaults alone.

    Absent is not an error: a machine keeping everything where indy expects it should not
    have to hold a file saying so. Present and carrying a key indy does not read is, because
    that is how a renamed key hides. Dropped in silence, a key left under its old name leaves
    its setting on the default, and a default registry that holds nothing reads exactly like
    a machine that never declared one.
    """
    path = CONFIG_PATH if path is None else path
    if not path.exists():
        return {}
    try:
        parsed = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f'{path}: {exc}') from exc
    unknown = sorted(set(parsed) - KNOWN_KEYS)
    if unknown:
        known = ', '.join(sorted(KNOWN_KEYS))
        raise ConfigError(f'{path}: unknown key(s) {", ".join(unknown)}; known: {known}')
    return parsed


# Settings are read at import, because every path below resolves from them. A fault is held
# rather than raised. Raised here, it would escape while the CLI is still importing, before
# any handler exists, and print as a traceback. main() reports the first one held and refuses
# to run a command.
CONFIG_FAULT: ConfigError | None = None

try:
    USER_CONFIG = load_user_config()
except ConfigError as fault:
    USER_CONFIG = {}
    CONFIG_FAULT = fault


def resolve_setting(key: str, config: dict[str, Any] | None = None) -> tuple[str, str]:
    """A setting's value, and the layer that supplied it: $env_var, then the config key, then the default.

    Each rung answers a different question — the variable is this shell, the config is
    this machine, the default is every machine that says nothing. A path setting's value
    comes back expanded.

    The source travels with the value because the value alone does not explain itself: an
    index that searches nothing is usually a config file that was never read, not a wrong
    path. Both come from the one decision here, so the source always names the layer the
    value came from.
    """
    setting = SETTINGS[key]
    config = USER_CONFIG if config is None else config
    if os.environ.get(setting.env_var):
        value, source = os.environ[setting.env_var], f'${setting.env_var}'
    elif config.get(key):
        value, source = str(config[key]), str(CONFIG_PATH)
    else:
        value, source = str(setting.default), 'default'
    if isinstance(setting.default, Path):
        value = str(Path(value).expanduser())
    return value, source


def resolve_path(key: str, config: dict[str, Any] | None = None) -> Path:
    return Path(resolve_setting(key, config)[0])


def resolve_extra_paths(config: dict[str, Any] | None = None) -> tuple[list[dict[str, str]], str]:
    """Non-repo roots to index, as [[extra_paths]] tables of name and path, and the layer that supplied them.

    The env var carries the same shape as JSON, for a one-off run against a directory
    that does not belong in the config file. Either layer holding anything else raises
    ConfigError naming the layer. Accepted, a malformed entry would fail later as a
    traceback from whichever command first walked the targets.
    """
    config = USER_CONFIG if config is None else config
    raw = os.environ.get('INDY_EXTRA_PATHS')
    if raw:
        source = layer = '$INDY_EXTRA_PATHS'
        try:
            entries = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ConfigError(f'{layer} is not valid JSON: {exc}') from exc
    elif EXTRA_PATHS_KEY in config:
        source, layer = str(CONFIG_PATH), f'{CONFIG_PATH}: {EXTRA_PATHS_KEY}'
        entries = config[EXTRA_PATHS_KEY]
    else:
        return [], 'default'
    well_formed = isinstance(entries, list) and all(
        isinstance(entry, dict) and all(isinstance(entry.get(key), str) for key in EXTRA_PATH_KEYS) for entry in entries
    )
    if not well_formed:
        raise ConfigError(f'{layer} must be a list of entries, each with a string name and path')
    # A setting written below the first [[extra_paths]] in TOML lands inside that table, so
    # an unread key here is as likely a misplaced setting as a typo, and either way it is refused.
    unknown = sorted({key for entry in entries for key in entry} - set(EXTRA_PATH_KEYS))
    if unknown:
        raise ConfigError(
            f'{layer}: unknown key(s) {", ".join(unknown)} in an entry; an entry takes {" and ".join(EXTRA_PATH_KEYS)}, '
            'and every other setting goes above the first [[extra_paths]]'
        )
    return list(entries), source


INDY_DIR = resolve_path('data_dir')
DB_PATH = INDY_DIR / 'indy.db'

# What an index run builds into before renaming the result over DB_PATH. Beside the index
# rather than in a temp directory because os.replace is only atomic within one filesystem,
# and that atomicity is the point — see storage.open_working_db().
WORKING_DB_PATH = INDY_DIR / 'indy.db.building'

# Where `indy watch` keeps the overlay it writes each save into, one file per index, named by
# storage.overlay_path() from the index's own path so that moving the index moves its overlay.
# Cache: losing it costs one catch-up. Cache is also the directory nothing replicates, and the
# overlay is written in place, which a replicated file must never be. See storage.attach_overlay().
OVERLAY_DIR = CACHE_HOME / 'indy' / 'overlays'

# Where scip-python is installed from the lockfile in src/indy/scip_python/, one directory per
# lockfile. Cache: losing it costs one `npm ci`.
SCIP_PYTHON_DIR = CACHE_HOME / 'indy' / 'scip-python'

REPOS_REGISTRY = resolve_path('repos_registry')
EXEMPLAR_REGISTRY = resolve_path('exemplar_registry')

try:
    EXTRA_PATHS_RAW: list[dict[str, str]] = resolve_extra_paths()[0]
except ConfigError as fault:
    EXTRA_PATHS_RAW = []
    CONFIG_FAULT = CONFIG_FAULT or fault

# The layer travels with the host, so an error that got no answer names what to change.
OLLAMA_HOST, OLLAMA_HOST_SOURCE = resolve_setting('ollama_host')
OLLAMA_MODEL = resolve_setting('ollama_model')[0]
EMBEDDING_DIM = 768  # nomic-embed-text output dimension

# Files to skip regardless of extension
SKIP_DIRS = {'.git', 'node_modules', '__pycache__', '.venv', 'venv', 'dist', 'build', '.mypy_cache', '.ruff_cache', '.pytest_cache'}
SKIP_FILES = {'uv.lock', 'package-lock.json', 'yarn.lock', 'Cargo.lock', 'go.sum', '.terraform.lock.hcl'}

# Extensions to index
CODE_EXTENSIONS = {
    '.py',
    '.go',
    '.js',
    '.mjs',
    '.cjs',
    '.ts',
    '.mts',
    '.cts',
    '.tsx',
    '.vue',
    '.astro',
    '.html',
    '.css',
    '.scss',
    '.sh',
    '.bash',
    '.zsh',
    '.bats',
    '.rs',
    '.rb',
    '.lua',
    '.tf',
    '.tfvars',
    '.hcl',
    '.sql',
}
# Code whose name carries no suffix. A suffix-less script is indexed by its shebang instead.
CODE_FILENAMES = {'Dockerfile'}
DOC_EXTENSIONS = {'.md', '.rst', '.txt'}
CONFIG_EXTENSIONS = {'.yaml', '.yml', '.toml', '.json'}

MAX_FILE_SIZE_BYTES = 500_000

HOME_PREFIX = str(Path.home())


def compact_path(absolute_path: str) -> str:
    """Replace the home directory prefix with ~ for cross-machine portability."""
    if absolute_path.startswith(HOME_PREFIX):
        return '~' + absolute_path[len(HOME_PREFIX) :]
    return absolute_path


def expand_path(db_path: str) -> str:
    """Expand a ~-prefixed path back to an absolute path for the current machine."""
    if db_path.startswith('~/'):
        return HOME_PREFIX + db_path[1:]
    return db_path


# Chunking
CODE_CHUNK_SIZE = 600
CODE_CHUNK_OVERLAP = 80
PROSE_CHUNK_SIZE = 400
PROSE_CHUNK_OVERLAP = 50

# The longest function or method kept whole as one chunk, in any language parsed by symbol.
SYMBOL_CHUNK_MAX_CHARS = 1_500

# nomic-embed-text runs at a 2048-token context under ollama, which 500s rather than
# truncating. Measured boundary is ~10,000 chars of prose; this leaves headroom for
# dense content like minified JSON, which tokenizes closer to 2 chars per token.
WHOLE_FILE_MAX_CHARS = 4_000

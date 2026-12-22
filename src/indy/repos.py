import json
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from pathlib import PurePosixPath

from indy.config import EXEMPLAR_REGISTRY
from indy.config import EXTRA_PATHS_RAW
from indy.config import REPOS_REGISTRY


@dataclass(frozen=True)
class Coverage:
    """What indy does with a target beyond indexing its files.

    `owned` is True for the targets `--owned` searches, False for the ones `--reference`
    searches, and None for a target that neither flag selects.
    """

    runs_scip_python: bool
    watched: bool
    has_worktrees: bool
    owned: bool | None


class TargetKind(StrEnum):
    """Where a target came from. Its coverage says what that means for scip-python, `indy watch` and the ownership filters."""

    OWNED = 'owned'
    EXEMPLAR = 'exemplar'
    EXTRA = 'extra'
    PATH = 'path'

    @property
    def coverage(self) -> Coverage:
        return KIND_COVERAGE[self]


# Exemplar clones change only when pulled, which a full index covers, so the watch leaves them
# out. A `--path` target is a one-off run, never a root the watch keeps current.
KIND_COVERAGE: dict[TargetKind, Coverage] = {
    TargetKind.OWNED: Coverage(runs_scip_python=True, watched=True, has_worktrees=True, owned=True),
    TargetKind.EXEMPLAR: Coverage(runs_scip_python=False, watched=False, has_worktrees=False, owned=False),
    TargetKind.EXTRA: Coverage(runs_scip_python=False, watched=True, has_worktrees=False, owned=None),
    TargetKind.PATH: Coverage(runs_scip_python=False, watched=False, has_worktrees=False, owned=None),
}


@dataclass(frozen=True)
class IndexTarget:
    """One indexable root: a portfolio repo, an exemplar clone, or a loose path."""

    name: str
    path: Path
    kind: TargetKind
    exclude: tuple[str, ...] = ()


class RegistryError(Exception):
    """A registry file that exists and cannot be read as one."""


def load_json_file(path: Path) -> dict:
    """Read a registry file, tolerating its absence so one missing file is not fatal."""
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise RegistryError(
            f'{path}: line {exc.lineno} is not valid JSON ({exc.msg}). `indy config show` names each registry indy reads.'
        ) from exc


def load_portfolio_repos() -> list[IndexTarget]:
    """Active repos we own, from repos.json. Indexed under their bare registry name.

    `status` is required, so a missing one is an error rather than a repo quietly
    left out of the index. Another tool reading the same registry may count a
    status-less entry as active. Skipping it silently would let the two disagree
    about which repos exist, with neither able to say so.
    """
    repos = load_json_file(REPOS_REGISTRY).get('repos', [])
    missing = [repo.get('name', '(unnamed)') for repo in repos if 'status' not in repo]
    if missing:
        raise RegistryError(
            f'{REPOS_REGISTRY}: status is required and is missing on: {", ".join(missing)}. '
            'Add "status": "active" to each entry indy should index.'
        )

    targets = []
    for repo in repos:
        if repo['status'] != 'active':
            continue
        path = Path(repo.get('path', '')).expanduser()
        if path.exists():
            targets.append(IndexTarget(name=repo['name'], path=path, kind=TargetKind.OWNED))
    return targets


def load_exemplar_repos() -> list[IndexTarget]:
    """Third-party clones kept as code exemplars, from exemplar-repos.json.

    Indexed under a qualified `owner/name`. Bare names collide with the portfolio —
    a clone commonly shares its name with a repo you own — which put one name in both
    the owned and exemplar sets and merged their chunks under one label.
    """
    targets = []
    for repo in load_json_file(EXEMPLAR_REGISTRY).get('repos', []):
        path = Path(repo.get('path', '')).expanduser()
        if not path.exists():
            continue
        targets.append(
            IndexTarget(
                name=f'{repo["owner"]}/{repo["name"]}',
                path=path,
                kind=TargetKind.EXEMPLAR,
                exclude=tuple(repo.get('index_exclude', [])),
            )
        )
    return targets


def load_extra_paths() -> list[IndexTarget]:
    """Configured non-repo paths (EXTRA_PATHS_RAW) that exist on disk."""
    targets = []
    for entry in EXTRA_PATHS_RAW:
        path = Path(entry['path']).expanduser()
        if path.exists():
            targets.append(IndexTarget(name=entry['name'], path=path, kind=TargetKind.EXTRA))
    return targets


def all_index_targets() -> list[IndexTarget]:
    return load_portfolio_repos() + load_exemplar_repos() + load_extra_paths()


def get_target_by_name(name: str) -> IndexTarget | None:
    """Look up one indexable target by name. Exemplars need their `owner/name` form."""
    for target in all_index_targets():
        if target.name == name:
            return target
    return None


def target_names(owned: bool) -> set[str]:
    """The names of every target whose kind `--owned` (True) or `--reference` (False) selects."""
    return {target.name for target in all_index_targets() if target.kind.coverage.owned is owned}


def is_excluded(relative_path: str, patterns: tuple[str, ...]) -> bool:
    """Whether the last pattern to match relative_path excludes it. A leading `!` re-includes.

    Each pattern is a glob over the whole path from the target's root, so `docs/**` covers
    a directory and `**/*.txt` a suffix at any depth.

    The ordering is what lets a repo drop a whole tree but keep one branch of it.
    FastAPI ships its docs in every language they are translated into, so `docs/*/**`
    then `!docs/en/**` indexes the English pages and skips every translation of them.
    """
    path = PurePosixPath(relative_path)
    excluded = False
    for pattern in patterns:
        negated = pattern.startswith('!')
        candidate = pattern[1:] if negated else pattern
        if path.full_match(candidate):
            excluded = not negated
    return excluded

"""The one door to git. Every git command indy runs goes through run_git."""

import subprocess
from pathlib import Path

# Every command indy runs reads a working tree or its index and finishes in well under a second
# on an ordinary repo. The deadline is only there so a git that never returns cannot hold an
# index run or a watch for good.
GIT_TIMEOUT_SECONDS = 60


class GitError(Exception):
    """git could not be run, or did not finish before GIT_TIMEOUT_SECONDS."""


def run_git(args: list[str], cwd: Path, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run `git <args>` in cwd and return what it printed and its exit status.

    A nonzero exit is returned rather than raised, because every command indy runs is a
    question. `git ls-files` outside a repo and `git check-ignore` matching nothing both exit
    nonzero, and each caller decides what its own command's status means. A git that is
    missing or does not finish raises GitError, since no caller can answer from that.
    """
    command = ['git', *args]
    try:
        return subprocess.run(command, cwd=cwd, input=stdin, capture_output=True, text=True, timeout=GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise GitError(f'`{" ".join(command)}` in {cwd} did not finish within {GIT_TIMEOUT_SECONDS}s') from exc
    except OSError as exc:
        raise GitError(f'`{" ".join(command)}` in {cwd} could not run: {exc}') from exc

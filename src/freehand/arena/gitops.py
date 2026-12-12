"""Compare committed, staged, unstaged and new files without writing anyone's real index."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from freehand.autopilot import CALM


def git(root: Path, *args: str, index: str = '', data: bytes | None = None) -> bytes:
    env = {k: v for k, v in os.environ.items() if k not in {'GIT_WORK_TREE', 'GIT_DIR', 'GIT_INDEX_FILE'}}
    if index:
        env['GIT_INDEX_FILE'] = index
    proc = subprocess.run(['git', *args], cwd=root, capture_output=True, env=env, input=data, timeout=90)
    if proc.returncode:
        raise ValueError(proc.stderr.decode(errors='replace').strip() or 'Git request failed.')
    return proc.stdout


def repo(path: Path) -> Path:
    try:
        root = Path(git(path, 'rev-parse', '--show-toplevel').decode().strip()).resolve()
    except (ValueError, OSError) as exc:
        raise ValueError('Choose a Git project: multi-build --repo ~/calm/projects/NAME "task"') from exc
    if CALM.resolve() not in root.parents or '.ai-worktrees' in root.relative_to(CALM.resolve()).parts:
        raise ValueError('Use a project checkout under ~/calm, not an existing race worktree.')
    return root


def head(root: Path) -> str:
    return git(root, 'rev-parse', '--verify', 'HEAD').decode().strip()


def clean(root: Path) -> None:
    if git(root, 'status', '--porcelain', '-uall'):
        raise ValueError('The checkout has local changes. Commit or stash them first; nothing was overwritten.')


def worktree(root: Path, path: Path, base: str) -> None:
    if path.exists():
        raise ValueError('Worktree path already exists.')
    git(root, 'worktree', 'add', '--detach', str(path), base)


def snapshot(path: Path, base: str) -> bytes:
    with TemporaryDirectory(dir=path.parent) as temp:
        index = str(Path(temp) / 'index')
        git(path, 'read-tree', 'HEAD', index=index)
        git(path, 'add', '-A', '--', '.', index=index)
        return git(path, 'diff', '--cached', '--binary', '--no-ext-diff', '--no-textconv', base, index=index)


def apply(root: Path, base: str, patch: bytes) -> None:
    if not patch:
        raise ValueError('Nothing to apply.')
    if head(root) != base:
        raise ValueError('HEAD changed since the race. Review the patch manually.')
    clean(root)
    git(root, 'apply', '--check', '--binary', '-', data=patch)
    git(root, 'apply', '--binary', '-', data=patch)

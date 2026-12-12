"""Exercise actual Git worktrees, patches and subprocess tests with simulated Managed receipts."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from freehand import autopilot
from freehand.arena import cli, gitops, runner


@pytest.fixture
def race(tmp_path, monkeypatch):
    root = tmp_path / 'repo'
    root.mkdir()
    gitops.git(root, 'init', '-q')
    gitops.git(root, 'config', 'user.name', 'test')
    gitops.git(root, 'config', 'user.email', 'test@example.invalid')
    (root / 'start').write_text('old')
    gitops.git(root, 'add', 'start')
    gitops.git(root, 'commit', '-qm', 'base')
    monkeypatch.setattr(gitops, 'CALM', tmp_path)
    monkeypatch.setattr(autopilot, 'CALM', tmp_path)
    monkeypatch.setattr(cli, 'STORE', tmp_path / 'state')
    monkeypatch.setattr(autopilot, 'quotas', lambda _: {n: {'personal': 90} for n in runner.MODELS})
    monkeypatch.setattr(runner, 'bridge', respond)
    monkeypatch.chdir(root)
    return root


def respond(action, request):
    if action == 'poll':
        return {'state': 'done', 'reply': 'Completed.'}
    prompt = Path(request['brief']).read_text()
    tree = Path(prompt.splitlines()[0].partition(': ')[2])
    assert tree.parent.name == 'repo' and 'build exactly this' in prompt
    (tree / 'start').write_text(request['agent'])
    (tree / 'added').write_bytes(b'\x00\x01')
    if request['agent'] == 'codex':
        gitops.git(tree, 'commit', '-qam', 'example commit')
    if request['agent'] == 'agy':
        assert 'codex.patch' in prompt and 'claude.patch' in prompt
    return {'terminal': request['agent']}


def test_race_same_commit_mixed_outputs_test_results_pick_and_synthesis(race):
    test = f'''{sys.executable} -c "assert open('start').read() != 'claude'"'''
    assert cli.main(['claude', 'codex', '--test', test, 'build exactly this']) == 0
    folder, = cli.STORE.iterdir()
    data = cli.entries(folder)
    assert data['codex']['test'] == 'pass' and data['claude']['test'] == 'fail (1)'
    assert not gitops.git(race, 'status', '--porcelain')
    assert cli.main(['--synthesize', 'gemini']) == 0
    assert cli.main(['--status']) == 0
    assert cli.main(['--watch']) == 0  # reattach never relaunches a completed worker
    assert cli.main(['--reply', 'claude']) == 0
    assert cli.main(['--pick', 'codex']) == 0
    assert (race / 'start').read_text() == 'codex' and (race / 'added').read_bytes() == b'\x00\x01'
    assert not gitops.git(race, 'diff', '--cached')
    assert cli.main(['--pick', 'claude']) == 2
    assert (race / 'start').read_text() == 'codex'


def test_preview_no_writes_rejects_dirty_or_ineligible(race, monkeypatch):
    assert cli.main(['--dry-run', 'build exactly this']) == 0
    assert not cli.STORE.exists()
    assert cli.main(['codex', 'codex', 'task']) == 2
    monkeypatch.setattr(autopilot, 'quotas', lambda _: {})
    assert cli.main(['build exactly this']) == 2
    (race / 'local').touch()
    with pytest.raises(ValueError, match='local changes'):
        gitops.clean(race)
    with pytest.raises(ValueError, match='HEAD changed'):
        gitops.apply(race, 'not current', b'patch')
    assert not cli.STORE.exists()

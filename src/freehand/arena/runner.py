"""Each entry has a separate worktree and durable state; no model-generated text is parsed as commands."""
from __future__ import annotations

import fcntl
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from freehand import autopilot
from freehand.arena import gitops

MODELS = {'codex': ('codex', 'gpt-6.3-astra'), 'claude': ('claude', 'opus'),
          'gemini': ('agy', 'gemini-4-neon-high'), 'grok': ('grok', 'grok-4.7')}


def save(path: Path, obj: dict) -> None:
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(obj, indent=2), encoding='utf-8')
    tmp.replace(path)


def bridge(action: str, request: dict) -> dict:
    script = autopilot.CALM / 'framework/tools/queued-tasks/fh_worker.py'
    python = shutil.which('python3.14') or str(autopilot.CALM / 'framework/tools/calm-env/.venv/bin/python')
    proc = subprocess.run([python, script, action], cwd=autopilot.CALM, input=json.dumps(request), text=True,
                          capture_output=True, timeout=150, check=True)
    result = json.loads(proc.stdout)
    if result.get('error'):
        raise ValueError(result['error'])
    return result


def launch(path: Path, spec: dict, entry: dict) -> None:
    tree = Path(entry['tree'])
    gitops.worktree(Path(spec['repo']), tree, spec['base'])
    brief = path.with_suffix('.md')
    job = f"Work only in this Git worktree: {tree}\n\n{spec['task']}"
    if spec.get('compare'):
        job += '\n\nSynthesize the best parts of these candidate patches:\n' + '\n'.join(spec['compare'])
    brief.write_text(job, encoding='utf-8')
    entry['state'] = 'starting'
    save(path, entry)
    agent, model = MODELS[entry['provider']]
    request = {'agent': agent, 'model': model, 'account': entry['account'], 'brief': str(brief),
               'interactive': sys.stdin.isatty() and sys.stderr.isatty(),
               'title': f"Race {spec['id']} · {path.stem}", 'sp': spec['sp']}
    entry.update(worker=bridge('launch', request), state='working')
    save(path, entry)


def check(path: Path, spec: dict, entry: dict) -> str:
    if not spec['test']:
        return 'not run'
    entry.update(state='testing')
    save(path, entry)
    with path.with_suffix('.test.log').open('wb') as output:
        try:
            proc = subprocess.run(shlex.split(spec['test']), cwd=entry['tree'], timeout=600, stdin=subprocess.DEVNULL,
                                  stdout=output, stderr=subprocess.STDOUT, env=dict(os.environ))
        except subprocess.TimeoutExpired:
            return 'timeout'
        except OSError as exc:
            output.write(str(exc).encode())
            return 'unavailable'
        return 'pass' if proc.returncode == 0 else f'fail ({proc.returncode})'


def finish(path: Path, spec: dict, entry: dict, reply: str) -> None:
    path.with_suffix('.reply').write_text(reply, encoding='utf-8')
    tree = Path(entry['tree'])
    patch = gitops.snapshot(tree, spec['base'])
    path.with_suffix('.patch').write_bytes(patch)
    entry['files'] = sum(line.startswith(b'diff --git ') for line in patch.splitlines())
    entry['test'] = check(path, spec, entry)
    if spec['test'] and gitops.snapshot(tree, spec['base']) != patch:
        entry['test'] += ' · changed files'
    entry['state'] = 'done'


def compete(path: Path, spec: dict, entry: dict[str, Any]) -> None:
    with path.with_suffix('.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # Another watcher already owns polling and test execution.
        saved = json.loads(path.read_text())
        if saved['state'] in {'done', 'failed', 'starting'}:
            return
        run_worker(path, spec, saved)


def run_worker(path: Path, spec: dict, entry: dict[str, Any]) -> None:
    try:
        if not entry.get('worker'):
            launch(path, spec, entry)
        deadline = time.monotonic() + 3600
        while time.monotonic() < deadline:
            time.sleep(3)
            response = bridge('poll', entry['worker'])
            if response['state'] == 'gone':
                raise ValueError('Chat closed before a completed reply.')
            if response['state'] == 'done':
                finish(path, spec, entry, response['reply'])
                break
        else:
            entry['state'] = 'paused'
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        entry.update(state='failed', error=str(exc)[:400])
    finally:
        entry['elapsed'] = round(time.time() - entry['start'], 1)
        save(path, entry)

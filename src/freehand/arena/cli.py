"""Freehand Model Arena: race, compare and deliberately apply exactly one reviewed patch."""
from __future__ import annotations

import argparse
import json
import re
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from rich.console import Console
from rich.live import Live
from rich.table import Table
from rich.text import Text

from freehand import autopilot
from freehand.arena import gitops, runner

OUT = Console(stderr=True)
STORE = autopilot.CALM / 'state/freehand-races'


def options(raw: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog='multi-build', description='Race subscription agents on a clean Git project.')
    parser.add_argument('--repo', type=Path, default=Path.cwd())
    parser.add_argument('--test', default='', help='Identical test command for each finished build, no shell.')
    parser.add_argument('--sp', '--skip-permissions', action='store_true')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--id', help='Reopen a race by id (default: most recent).')
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument('--status', action='store_true')
    actions.add_argument('--watch', action='store_true')
    for action in ('diff', 'pick', 'synthesize', 'reply'):
        actions.add_argument('--' + action, metavar='PROVIDER')
    parser.add_argument('words', nargs='*', help='[codex claude gemini grok] "build request"')
    return parser.parse_intermixed_args(raw)


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def entries(folder: Path) -> dict[str, dict]:
    return {p.stem: read(p) for p in sorted(folder.glob('*.json')) if p.name != 'race.json'}


def board(folder: Path, spec: dict) -> Table:
    data = entries(folder)
    table = Table(title=f"Freehand · {spec['id']}", expand=True, header_style='bold cyan')
    table.add_column('Race')
    for name in data:
        table.add_column(name, ratio=1)
    table.add_row('State', *(Text(item['state']) for item in data.values()))
    table.add_row('Time', *(f"{item.get('elapsed', time.time() - item['start']):.0f}s" for item in data.values()))
    table.add_row('Changed', *(changes(item) for item in data.values()))
    table.add_row('Tests', *(Text(item.get('test', '—')) for item in data.values()))
    table.add_row('Result', *(preview(folder, name, item) for name, item in data.items()))
    return table


def preview(folder: Path, name: str, item: dict) -> Text:
    reply = folder / f'{name}.reply'
    if reply.exists():
        return Text(' '.join(reply.read_text().split())[:140])
    return Text(item.get('error') or item['account'])


def changes(item: dict) -> str:
    if 'files' in item:
        return f"{item['files']} files"
    if item['state'] == 'working':
        try:
            rows = gitops.git(Path(item['tree']), 'status', '--porcelain', '-uall')
            return f'{len(rows.splitlines())} files'
        except (OSError, ValueError):
            pass
    return '—'


def watch(folder: Path, spec: dict, workers: list[threading.Thread]) -> int:
    for worker in workers:
        worker.start()
    try:
        with Live(board(folder, spec), console=OUT, auto_refresh=False) as display:
            while any(worker.is_alive() for worker in workers) or any(
                    e['state'] in {'working', 'testing'} for e in entries(folder).values()):
                time.sleep(1)
                display.update(board(folder, spec), refresh=True)
            display.update(board(folder, spec), refresh=True)
    except KeyboardInterrupt:
        # Do not abandon a managed launch between opening the terminal and saving its receipt.
        while any(e['state'] in {'preparing', 'starting'} for e in entries(folder).values()):
            if not any(worker.is_alive() for worker in workers):
                break
            time.sleep(.2)
        OUT.print(f"Workers may still be active. multi-build --id {spec['id']} --watch")
        return 130
    OUT.print(f"Results: {folder}\nmulti-build --id {spec['id']} --diff NAME | --reply NAME | --pick NAME | --synthesize NAME")
    return 0 if all(e['state'] == 'done' for e in entries(folder).values()) else 1


def roster(names: list[str], task: str, root: Path) -> dict[str, str]:
    data = autopilot.quotas(f'{root}\n{task}')
    available = {}
    for name in names:
        eligible = {acct: pct for acct, pct in data.get(name, {}).items() if pct > autopilot.RESERVE}
        if not eligible:
            raise ValueError(f'{name}: no eligible subscription above 5%. No workers started.')
        preferred = 'main' if name == 'gemini' else 'personal'
        available[name] = preferred if preferred in eligible else max(eligible, key=eligible.get)
    return available


def worker(folder: Path, spec: dict, name: str, provider: str, account: str) -> threading.Thread:
    path = folder / f'{name}.json'
    tree = autopilot.CALM / '.ai-worktrees' / Path(spec['repo']).name / f"race-{spec['id']}-{name}"
    item = {'state': 'preparing', 'start': time.time(), 'account': account, 'provider': provider, 'tree': str(tree)}
    runner.save(path, item)
    return threading.Thread(target=runner.compete, args=(path, spec, item), daemon=True)


def start(args: argparse.Namespace) -> int:
    root = gitops.repo(args.repo)
    names = []
    words = list(args.words)
    while words and words[0] in runner.MODELS:
        names.append(words.pop(0))
    names = names or ['codex', 'claude', 'gemini']
    if len(set(names)) != len(names) or len(names) < 2:
        raise ValueError('Select at least two different subscription providers.')
    task = ' '.join(words).strip() or (input('Build: ') if sys.stdin.isatty() else sys.stdin.read()).strip()
    if not task:
        raise ValueError('Provide a build request.')
    gitops.clean(root)
    selected = roster(names, task, root)
    race_id = datetime.now().strftime('%Y%m%d-%H%M%S-') + secrets.token_hex(2)
    spec = {'id': race_id, 'repo': str(root), 'base': gitops.head(root), 'task': task, 'sp': args.sp, 'test': args.test}
    OUT.print(Text(f"{root.name} · {spec['base'][:9]} · " + ' vs '.join(f'{n}/{a}' for n, a in selected.items())))
    if args.dry_run:
        OUT.print('Preview only · no worktrees, agents or model calls.')
        return 0
    folder = STORE / race_id
    folder.mkdir(mode=0o700, parents=True)
    runner.save(folder / 'race.json', spec)
    OUT.print(f'Race {race_id} · Ctrl-C detaches; --watch reconnects.')
    return watch(folder, spec, [worker(folder, spec, n, n, a) for n, a in selected.items()])


def synthesize(folder: Path, spec: dict, name: str, dry_run: bool) -> int:
    if name not in runner.MODELS:
        raise ValueError('Choose codex, claude, gemini or grok for synthesis.')
    key = f'mix-{name}'
    if key in entries(folder):
        raise ValueError('This synthesis already exists. Choose another model.')
    patches = [str(folder / f'{n}.patch') for n, item in entries(folder).items()
               if not n.startswith('mix-') and item['state'] == 'done' and item['files']]
    if len(patches) < 2:
        raise ValueError('Need two completed, non-empty patches for synthesis.')
    account = roster([name], spec['task'], Path(spec['repo']))[name]
    if dry_run:
        OUT.print(f'{name} · {len(patches)} patches · no worker started.')
        return 0
    spec = dict(spec, compare=patches)
    return watch(folder, spec, [worker(folder, spec, key, name, account)])


def reopen(args: argparse.Namespace) -> int:
    race_id = args.id or max((p.parent.name for p in STORE.glob('*/race.json')), default='')
    if not re.fullmatch(r'\d{8}-\d{6}-[a-f0-9]{4}', race_id):
        raise ValueError('No matching race. Run multi-build with a task first.')
    folder = STORE / race_id
    spec = read(folder / 'race.json')
    current = entries(folder)
    if args.watch and not args.dry_run:
        workers = [threading.Thread(target=runner.compete, args=(folder / f'{name}.json', spec, item), daemon=True)
                   for name, item in current.items() if item.get('worker') and item['state'] in {'working', 'paused', 'testing'}]
        return watch(folder, spec, workers)
    if args.synthesize:
        return synthesize(folder, spec, args.synthesize, args.dry_run)
    name = args.pick or args.diff or args.reply
    if not name:
        OUT.print(board(folder, spec))
        OUT.print(Text(spec['repo']))
        return 0
    if name not in current or current[name]['state'] != 'done':
        raise ValueError('Choose a completed build from --status.')
    if args.reply:
        OUT.print(Text((folder / f'{name}.reply').read_text()))
        return 0
    patch = (folder / f'{name}.patch').read_bytes()
    if not args.pick:
        sys.stdout.buffer.write(patch)
        return 0
    root = gitops.repo(Path(spec['repo']))
    if not args.id and gitops.repo(args.repo) != root:
        raise ValueError('Specify --id to apply outside the current project.')
    if not args.dry_run:
        gitops.apply(root, spec['base'], patch)
        OUT.print(Text(f'Applied {name} in {root} · unstaged. Review with git status.'))
    return 0


def main(raw: list[str]) -> int:
    args = options(raw)
    OUT.print('Freehand · Model Arena')
    try:
        if any((args.id, args.watch, args.status, args.diff, args.pick, args.reply, args.synthesize)):
            return reopen(args)
        return start(args)
    except (ValueError, OSError, EOFError, subprocess.SubprocessError) as exc:
        OUT.print(Text(str(exc), style='yellow'))
        return 2

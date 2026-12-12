"""Select a signed-in subscription, never an API key. Only explicit handoffs share session history."""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from freehand.runtime import auth, subscriptions

CALM = Path.home() / "calm"
NAMES = {"codex": "Codex", "claude": "Claude", "gemini": "Gemini", "grok": "Grok"}
RESERVE = 5
LIMIT = re.compile(r"(?:usage.limit|rate.limit|insufficient_quota|quota (?:exhausted|exceeded)|"
                   r"out of (?:credits|quota)|HTTP 429|too many requests|limit reached)", re.I)
Snapshot = dict[str, dict[str, float]]


def accounts() -> dict[str, str]:
    choices = {"codex": "personal", "claude": "personal", "gemini": "main", "grok": "personal"}
    if directory := os.environ.get("CLAUDE_CONFIG_DIR"):
        choices["claude"] = Path(directory).name if Path(directory).name != ".claude" else "personal"
    if directory := os.environ.get("ANTIGRAVITY_CLI_DATA_DIR"):
        choices["gemini"] = "main" if "/.agy-profiles/main/" in directory else "unknown"
    return choices


def quotas(task: str) -> Snapshot:
    tools = CALM / "framework/tools"
    try:
        proc = subprocess.run([tools / "calm-env/.venv/bin/python", tools / "auto-launcher/fh_plans.py"],
                              cwd=CALM, input=task, text=True, capture_output=True, timeout=10, check=True)
        data = json.loads(proc.stdout)
        return {name: {a: float(v) for a, v in data.get(name, {}).items() if isinstance(v, (float, int))
                       and math.isfinite(v) and 0 <= v <= 100} for name in NAMES}
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return {}


def remaining(data: Snapshot) -> dict[str, float]:
    return {k: data[k][acct] for k, acct in accounts().items() if acct in data.get(k, {})}


def line(data: Snapshot, *, compact: bool = False) -> str:
    left = remaining(data)
    def cell(name: str) -> str:
        label = name[:2] if compact else name
        return label + (f" {left[name.lower()]:.0f}%" if name.lower() in left else " ?")
    return "  ".join(map(cell, NAMES.values()))


def candidates(data: Snapshot, skip: str = "", *, images: bool = False) -> list[str]:
    left = remaining(data)
    return sorted((name for name, pct in left.items() if pct > RESERVE and name != skip
                   and (not images or name == "codex")), key=lambda name: -left[name])


def pick(data: Snapshot, *, skip: str = "", images: bool = False) -> str:
    for name in candidates(data, skip, images=images):
        if name == "codex":
            if auth.Store().has_login():
                return name
            continue
        try:
            subscriptions.verify(name)
            if name == "gemini":
                subscriptions.check_gemini_quota(lambda: None)
            return name
        except subscriptions.PlanError:
            continue
    raise ValueError("No verified subscription above 5% with current quota data. No API fallback.")


def prepare(args: Any, cwd: Path) -> str:
    if args.command or args.cont or args.resume is not None or args.provider or args.api_base or args.api_key_env:
        raise ValueError("Use --auto for a new session without provider or API options.")
    if args.session_model:
        raise ValueError("Choose --auto or a specific model, not both.")
    print("Auto · checking signed-in plans…", file=sys.stderr, flush=True)
    if args.task == "-":
        args.task = sys.stdin.read()
    scope = f"{cwd}\n{args.task or args.first or ''}"
    data = quotas(scope)
    name = pick(data)
    print(f"{line(data)}  →  {NAMES[name]} · subscription", file=sys.stderr, flush=True)
    args.provider = name
    return scope


class Monitor:
    """No CLI calls on the draw path. Refresh only when the UI is active."""
    def __init__(self, scope: str, refresh: Callable[[], None]) -> None:
        self.scope, self.refresh = scope, refresh
        self.data: Snapshot = {}
        self.updated = 0.0
        self.running = False
        self.offer = ""

    def update(self, *, force: bool = False) -> None:
        if self.running or (not force and time.monotonic() - self.updated < 45):
            return
        self.running = True

        def load() -> None:
            try:
                self.data = quotas(self.scope)
                self.updated = time.monotonic()
            finally:
                self.running = False
                self.refresh()

        threading.Thread(target=load, name="freehand-quotas", daemon=True).start()

    def footer(self) -> str:
        self.update()
        return "Auto · " + (line(self.data, compact=True) if self.updated else "quotas…")

    def after(self, status: str, summary: str, current: str, images: bool) -> str:
        self.update(force=True)
        self.offer = ""
        low = remaining(self.data).get(current, 100) <= RESERVE
        if status in ("done", "replied") and not low:
            return ""
        if not low and not LIMIT.search(str(summary)) and current not in subscriptions.LABELS:
            return ""
        options = candidates(self.data, current, images=images)
        if not options:
            return "No other eligible plan yet. /quotas to refresh. No API fallback."
        self.offer = options[0]
        reason = "Quota low" if low else "Plan limit" if LIMIT.search(str(summary)) else "Plan unavailable"
        return (f"{reason}. /handoff {self.offer} to share this history with {NAMES[self.offer]} "
                "and continue. No switch until you confirm.")

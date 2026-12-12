from __future__ import annotations

import pytest
from repl_driver import Driver, wait_until

from freehand import autopilot as pilot
from freehand import cli, session

DATA = {"codex": {"personal": 20, "shared": 98}, "claude": {"personal": 75},
        "gemini": {"main": 0}, "grok": {"personal": 1}}


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CLI_DATA_DIR", raising=False)
    monkeypatch.setattr(pilot, "quotas", lambda task: DATA)
    monkeypatch.setattr(pilot.auth.Store, "has_login", lambda self: True)
    monkeypatch.setattr(pilot.subscriptions, "verify", lambda name: name)


def test_auto_selects_verified_current_account_and_never_an_api(monkeypatch):
    assert pilot.pick(DATA) == "claude"
    assert pilot.candidates(DATA, images=True) == ["codex"]
    assert pilot.candidates({"anthropic": {"personal": 100}, "codex": {"personal": 5}}) == []

    def unavailable(name):
        raise pilot.subscriptions.PlanError(name)

    monkeypatch.setattr(pilot.subscriptions, "verify", unavailable)
    assert pilot.pick(DATA) == "codex"
    monkeypatch.setattr(pilot.auth.Store, "has_login", lambda self: False)
    with pytest.raises(ValueError, match="No API fallback"):
        pilot.pick(DATA)


def test_cli_scope_preserves_the_task_and_rejects_conflicting_options(monkeypatch):
    def capture(task, cwd, overrides, *args, **kwargs):
        assert overrides == {"provider": "claude", "auto_plan": True}
        assert task == "a task"
        return 0

    monkeypatch.setattr(cli, "run_print", capture)
    assert cli.main(["--auto", "-p", "a task"]) == 0
    for flags in (["--provider", "anthropic"], ["--api-key-env", "SECRET"], ["-c"], ["--model", "opus"]):
        assert cli.main(["--auto", *flags, "-p", "stop"]) == 2


def test_limit_offers_handoff_without_sharing_history(monkeypatch):
    monitor = pilot.Monitor("repo", lambda: None)
    monitor.data, monitor.updated = DATA, 1
    monkeypatch.setattr(monitor, "update", lambda **kw: None)
    assert "Cl 75%" in monitor.footer()
    assert "/handoff claude" in monitor.after("stopped_usage_limit", "Usage limit reached", "codex", False)
    assert "No API fallback" in monitor.after("error", "HTTP 429", "codex", True)
    assert not monitor.after("done", "ok", "codex", False)


def test_handoff_is_opt_in_and_keeps_history(tmp_path, monkeypatch):
    d = session.create(tmp_path, interactive=True, overrides={"auto_plan": True})
    app = Driver(d, tmp_path)
    calls = []
    try:
        app.app.agent.items = [{"role": "user", "content": "remember the blue label"}]
        monkeypatch.setattr(app.app, "start_turn", calls.append)
        app.send("/quotas\r")
        wait_until(lambda: "Claude 75%" in app.out)
        app.send("/handoff gemini\r")
        wait_until(lambda: "No switch made" in app.out)
        assert not calls
        app.send("/handoff claude\r")
        wait_until(lambda: bool(calls))
        assert len(calls) == 1 and app.app.agent.provider.name == "claude"
        assert "remember the blue label" in str(app.app.agent.items)
        assert not session.load_settings().get("provider")
    finally:
        app.quit()

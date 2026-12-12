"""No provider programs, personal logins or network in these tests."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from repl_driver import Driver, wait_until

from freehand import cli, session
from freehand.runtime import auth, providers
from freehand.runtime import subscriptions as plans
from freehand.runtime.agent import Agent, Cancelled

RUN_CLI = plans.run


@pytest.fixture(autouse=True)
def installed(monkeypatch):
    monkeypatch.setattr(plans, "executable", lambda n: "/bin/" + plans.BIN[n])
    monkeypatch.setattr(plans, "run", lambda *a, **kw: pytest.fail("unexpected subprocess"))


@pytest.mark.parametrize("name", plans.LABELS)
def test_login_never_reads_a_key_and_defaults_only_on_request(name, monkeypatch, tmp_path, isolated_home):
    monkeypatch.setattr(plans, "verify", lambda n: n)
    monkeypatch.setattr(cli, "login_key", lambda *a, **kw: pytest.fail("asked for a key"))
    assert cli.main(["login", name]) == 0
    assert session.load_settings() == {}
    assert cli.main(["login", name, "--default"]) == 0
    cfg = session.new_config(tmp_path, interactive=True)
    assert cfg["provider"] == name and cfg["model"] == plans.DEFAULTS[name]
    assert cfg["api_key_env"] is None and not (isolated_home / "auth.json").exists()
    assert cli.main(["login", name, "--key-env", "ANY_KEY"]) == 2
    assert cli.main(["--provider", name, "--api-base", "https://example.invalid", "-p", "stop"]) == 2


@pytest.mark.parametrize(("name", "result"), [
    ("claude", '{"loggedIn":true,"apiProvider":"firstParty","authMethod":"apiKey","subscriptionType":"max"}'),
    ("claude", '{"loggedIn":true,"apiProvider":"firstParty","authMethod":"claude.ai","subscriptionType":"free"}'),
    ("gemini", "Signed in using API Key"), ("grok", "Using API key"),
])
def test_unverified_login_stops_before_prompt_and_leaves_defaults(name, result, monkeypatch, tmp_path):
    def probe(argv, data="", **kw):
        assert not data and "-p" not in argv
        return result

    monkeypatch.setattr(plans, "run", probe)
    assert cli.main(["login", name, "--default"]) == 1
    assert session.load_settings() == {}
    a = Agent(session.create(tmp_path, interactive=False, overrides={"provider": name}))
    a.start()
    assert a.credentials() == (None, name)
    with pytest.raises(providers.HTTPStatusError, match="400"):
        a.provider.send(a, *a.credentials())


def test_no_ambient_key_gateway_or_cloud_auth(monkeypatch):
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_OAUTH_TOKEN",
                "GEMINI_API_KEY", "GOOGLE_CLOUD_PROJECT", "GOOGLE_API_KEY", "GROK_API_KEY", "XAI_API_KEY"):
        monkeypatch.setenv(var, "not-used")
        assert var not in plans.environment()
    for key in ("gateway", "api_key_env", "auth", "api_base", "request_extra"):
        assert plans.problem({"provider": "claude", key: "custom"})
    assert plans.problem({"provider": "gemini", "model": "claude-opus-5-5"})


def test_empty_gemini_quota_stops_before_prompt(monkeypatch):
    def probe(argv, **kw):
        assert argv[1:] == ["usage", "--json"]
        return json.dumps({"command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
            {"remaining_fraction": 0.7}, {"remaining_fraction": 0}]}]}}})

    monkeypatch.setattr(plans, "run", probe)
    with pytest.raises(plans.PlanError, match="quota"):
        plans.check_gemini_quota(lambda: None)


@pytest.mark.parametrize("name", plans.LABELS)
def test_cli_two_turn_round_trip(name, tmp_path, monkeypatch):
    monkeypatch.setattr(plans, "verify", lambda n, check: n)
    monkeypatch.setattr(plans, "check_gemini_quota", lambda check: None)
    requests = []

    def respond(args, data, timeout, check):
        assert "private task" in data and "private task" not in str(args)
        assert "--json-schema" in args and args[0] == "/bin/" + plans.BIN[name]
        requests.append(data)
        bash = [{"command": "echo test-output", "description": "Check output"}] if len(requests) == 1 else []
        payload = {"structured_output": {"bash": bash, "text": "" if bash else "ok"},
                   "usage": {"input_tokens": 3, "output_tokens": 2}}
        if name == "gemini":
            assert json.loads(data)["event"] == "user"
            return json.dumps({"event": "result", "result": {**payload, "status": "SUCCESS"}}) + "\n"
        return json.dumps({**payload, "subtype": "success"})

    monkeypatch.setattr(plans, "run", respond)
    d = session.create(tmp_path, interactive=False, overrides={"provider": name})
    (d / "task.md").write_text("private task")
    agent = Agent(d)
    assert agent.run() == 0
    assert len(requests) == 2 and "test-output" in requests[1]
    assert agent.meta["auth"] == name and agent.meta["tool_calls"] == 1
    assert agent.meta["input_tokens"] == 6 and not agent.meta["cost_known"]
    assert agent.items[-2]["content"] == "ok" or agent.items[-1]["content"] == "ok"


def test_picker_login_switches_and_converts_without_changing_default(tmp_path, monkeypatch):
    monkeypatch.setattr(plans, "verify", lambda n: n)
    monkeypatch.setattr(auth.Store, "has_login", lambda self: True)
    d = session.create(tmp_path, interactive=True)
    drv = Driver(d, tmp_path)
    try:
        drv.app.agent.items = [{"role": "user", "content": "remember this"}]
        drv.send("/login\r")
        wait_until(lambda: drv.app.asking == "Sign in")
        drv.send("\x1b[B" * 5 + "\r")
        wait_until(lambda: "Using Gemini plan" in drv.out)
        drv.send("/model\r")
        wait_until(lambda: drv.app.asking == "Model")
        drv.send("grok\r")
        wait_until(lambda: "Using Grok plan" in drv.out)
        for choice, label in (("claude/sonnet", "Using Claude plan"), ("chatgpt", "Using ChatGPT plan")):
            drv.send(f"/model {choice}\r")
            wait_until(lambda label=label: label in drv.out)
        saved = json.loads((d / "config.json").read_text())
        assert saved["provider"] == providers.RESPONSES and saved["auth"] == "chatgpt"
        assert "remember this" in str(drv.app.agent.items)
        assert not session.load_settings().get("provider")
    finally:
        drv.quit()


def test_explicit_subscription_resume_never_runs_old_api_session(tmp_path):
    d = session.create(tmp_path, interactive=False, overrides={"provider": "anthropic"})
    assert cli.run_print("do not send", tmp_path, {"provider": "claude"}, resume=d.name) == 2


def test_cli_cancellation_stops_child(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / "calm").mkdir()

    def cancel():
        raise Cancelled()

    with pytest.raises(Cancelled):
        RUN_CLI([sys.executable, "-c", "import time; time.sleep(20)"], check=cancel)


def test_models_honors_provider_before_or_after_subcommand(capsys):
    for args in (["--provider", "claude", "models"], ["models", "--provider", "claude"]):
        assert cli.main(args) == 0
        assert capsys.readouterr().out.splitlines() == plans.CLAUDE_MODELS


def test_explicit_gemini_api_preset_keeps_the_key_path(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "login_key", lambda args, label, p, key: seen.append((args.service, key)) or 0)
    assert cli.main(["login", "gemini-api"]) == 0
    assert seen == [("gemini", "GEMINI_API_KEY")]


def test_launcher_status_distinguishes_selected_and_saved_providers(capsys):
    session.write_settings({"provider": "openai-responses"})
    cli.main(["--provider", "anthropic", "status"])
    text = capsys.readouterr().out
    assert "Selected provider: anthropic" in text and "Saved default: openai-responses" in text
    assert session.load_settings()["provider"] == "openai-responses"


def test_codex_launcher_rejects_key_fallback(monkeypatch):
    monkeypatch.setattr(auth.Store, "has_login", lambda self: False)
    monkeypatch.setenv("OPENAI_API_KEY", "not-used")
    assert cli.main(["--provider", "codex", "-p", "stop"]) == 1
    assert cli.main(["--provider", "codex", "--api-base", "https://example.invalid"]) == 2


def test_codex_route_and_literal_message(monkeypatch, tmp_path):
    monkeypatch.setattr(auth.Store, "has_login", lambda self: True)
    session.write_settings({"provider": "anthropic", "model": "claude-opus-5-5", "auth": "api_key"})

    def capture(cwd, args, overrides):
        cfg = session.new_config(tmp_path, interactive=True, overrides=overrides)
        assert cfg["auth"] == "chatgpt" and cfg["provider"] == providers.RESPONSES
        assert cfg["api_base"] == providers.Responses.api_base
        assert cfg["model"] == "gpt-6.3-astra"
        assert args.first == "--sp claude"
        return 0

    monkeypatch.setattr(cli, "run_interactive", capture)
    assert cli.main(["--provider", "codex", "--model", "gpt-6.3-astra", "--", "--sp claude"]) == 0

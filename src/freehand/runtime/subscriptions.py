"""Personal subscription transports. Only the installed, unmodified vendor CLIs handle authentication."""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

LABELS = {"gemini": "Gemini plan", "grok": "Grok plan", "claude": "Claude plan"}
BIN = {"gemini": "agy", "grok": "grok", "claude": "claude"}
LOGIN = {"gemini": "agy login", "grok": "grok login", "claude": "claude auth login"}
DEFAULTS = {"gemini": "gemini-4-neon-high", "grok": "grok-4.7", "claude": "opus"}
CLAUDE = ["--safe-mode", "--setting-sources", ""]
CLAUDE_MODELS = ["opus", "sonnet", "haiku"]
EFFORTS = {"gemini": [], "grok": ["low", "medium", "high"], "claude": ["low", "medium", "high", "xhigh", "max"]}


class PlanError(Exception):
    """Safe to display. Never include raw CLI output or authentication data."""


def environment() -> dict[str, str]:
    # In particular do not inherit keys, cloud/gateway switches, OAuth overrides or nested agent session IDs.
    keep = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "TMPDIR", "SYSTEMROOT", "APPDATA", "LOCALAPPDATA",
            "USERPROFILE", "CLAUDE_CONFIG_DIR", "ANTIGRAVITY_CLI_DATA_DIR", "XDG_CONFIG_HOME")
    return {k: os.environ[k] for k in keep if k in os.environ}


def executable(name: str) -> str:
    path = shutil.which(BIN[name])
    if not path or not os.path.isabs(path):
        raise PlanError(f"Install {BIN[name]} on PATH and run `{LOGIN[name]}`.")
    return path


def run(argv: list[str], data: str = "", timeout: float = 15, check: Callable[[], None] = lambda: None) -> str:
    # stdin keeps conversation data out of ps. communicate drains both ends even for a large transcript.
    workspace = Path.home() / "calm"
    deadline = time.monotonic() + timeout
    try:
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              env=environment(), cwd=workspace if workspace.is_dir() else None,
                              start_new_session=True) as proc:
            payload = data.encode()
            try:
                while True:
                    check()
                    if time.monotonic() >= deadline:
                        raise PlanError(f"{Path(argv[0]).name} timed out. Check its sign-in and quota.")
                    try:
                        out, _ = proc.communicate(payload, timeout=0.15)
                        break
                    except subprocess.TimeoutExpired:
                        payload = None
            finally:
                if proc.poll() is None:
                    with contextlib.suppress(ProcessLookupError):
                        if os.name == "posix":
                            os.killpg(proc.pid, signal.SIGKILL)
                        else:
                            proc.kill()
            if not proc.returncode:
                return out.decode(errors="replace")
    except OSError:
        pass
    raise PlanError(f"{Path(argv[0]).name} failed. Check the CLI sign-in, model and quota; no API fallback.")


def parse(raw: str) -> dict[str, Any]:
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    raise PlanError("Invalid CLI response. Update the provider CLI and retry.")


def verify(name: str, check: Callable[[], None] = lambda: None) -> str:
    exe = executable(name)
    try:
        if name == "claude":
            info = parse(run([exe, *CLAUDE, "auth", "status", "--json"], check=check))
            tier = info.get("subscriptionType")
            if (info.get("loggedIn") is True and info.get("authMethod") == "claude.ai"
                    and info.get("apiProvider") == "firstParty"
                    and tier in ("pro", "max", "ultra", "team", "enterprise")
                    and not info.get("apiKeySource")):
                return "Claude " + tier.title()
        elif name == "grok":
            if "You are logged in with grok.com." in run([exe, "models"], check=check).splitlines():
                return "grok.com"
        elif "(Google OAuth)" in run([exe, "login", "--status"], check=check):
            return "Google OAuth · Antigravity"
    except PlanError:
        pass
    raise PlanError(f"Could not verify {LABELS[name]} sign-in. Run `{LOGIN[name]}`; no API fallback.")


def models(name: str) -> list[str]:
    if name == "claude":
        return list(CLAUDE_MODELS)
    raw = run([executable(name), "models"])
    return re.findall(rf"^\s*(?:[-*] )?({name}-[\w.-]+)(?=\s|$)", raw, re.MULTILINE) or [DEFAULTS[name]]


def problem(cfg: dict[str, Any]) -> str | None:
    name = cfg["provider"]
    if (cfg.get("gateway") or cfg.get("api_base") not in (None, "", f"cli://{BIN[name]}") or cfg.get("api_key_env")
            or cfg.get("auth") not in (None, "auto") or cfg.get("request_extra") or cfg.get("max_output_tokens")):
        return "Subscriptions use only the official CLI. Remove custom endpoints, keys, auth and API options."
    model = cfg.get("model") or DEFAULTS[name]
    if not ((name == "claude" and model in CLAUDE_MODELS) or re.fullmatch(rf"{name}-[\w.-]+", model)):
        return f"Choose a {name} model from `freehand models --provider {name}`."
    try:
        executable(name)
    except PlanError as exc:
        return str(exc)
    return None


def schema(tools: list[dict[str, Any]]) -> dict[str, Any]:
    fields = {"text": {"type": "string", "description": "Your reply, or empty while calling bash."}}
    if tools:
        tool = tools[0]
        fields["bash"] = {"type": "array", "description": tool["description"] + " Empty for a final reply.",
                          "items": tool["parameters"]}
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def command(name: str, body: dict[str, Any]) -> tuple[list[str], str]:
    request = ("Return the next assistant turn for this Freehand transcript. Use only the structured output; "
               "never use native tools. Freehand executes any bash entries you return.\n" + json.dumps(body))
    args = [executable(name), "--model", body["model"], "--json-schema", json.dumps(schema(body["tools"]))]
    effort = body.get("effort")
    if name == "gemini":
        settings = {"toolPermission": "request-review", "allowNonWorkspaceAccess": False,
                    "permissions": {"deny": ["*"]}}
        args += ["--disable-slash-commands", "--sandbox", "--settings", json.dumps(settings),
                 "--input-format", "stream-json", "--output-format", "stream-json", "-p", ""]
        return args, json.dumps({"event": "user", "message": {"role": "user", "content": request}}) + "\n"
    args += ["--tools", "", "--output-format", "json"]
    if effort in EFFORTS[name]:
        args += ["--effort", effort]
    if name == "claude":
        args += [*CLAUDE, "--no-session-persistence"]
    else:
        args += ["--no-memory", "--no-subagents", "--disable-web-search", "--permission-mode", "dontAsk"]
    return [*args, "-p"], request


def usage(data: dict[str, Any]) -> dict[str, Any]:
    cached = data.get("cache_read_input_tokens", data.get("cache_read_tokens", 0))
    written = data.get("cache_creation_input_tokens", 0)
    # Antigravity already includes cache reads in input_tokens.
    total = data.get("input_tokens", 0) + (0 if "cache_read_tokens" in data else cached + written)
    return {"input_tokens": total, "output_tokens": data.get("output_tokens", 0),
            "input_tokens_details": {"cached_tokens": cached, "cache_write_tokens": written},
            "output_tokens_details": {"reasoning_tokens": data.get("thinking_tokens", data.get("reasoning_tokens", 0))}}


def decode(name: str, raw: str, body: dict[str, Any]) -> dict[str, Any]:
    if name == "gemini":
        final = parse(raw.strip().split("\n")[-1])
        result = final.get("result") or {}
        success = final.get("event") == "result" and result.get("status") == "SUCCESS"
    else:
        result = parse(raw)
        success = result.get("subtype") == "success" and not result.get("is_error")
    obj = result.get("structured_output")
    if not success or not isinstance(obj, dict) or not isinstance(obj.get("text"), str):
        raise PlanError(f"{BIN[name]} did not return a structured turn. Check subscription quota and model.")
    calls = obj.get("bash", [])
    if (not isinstance(calls, list) or (calls and not body["tools"]) or any(
            not isinstance(c, dict) or not isinstance(c.get("command"), str)
            or not isinstance(c.get("description"), str) for c in calls)):
        raise PlanError("Invalid CLI tool response. Nothing was run.")
    message = {"role": "assistant", "content": obj["text"]}
    if calls:
        message["tool_calls"] = [{"type": "function", "id": uuid.uuid4().hex,
                                  "function": {"name": "bash", "arguments": json.dumps(c)}} for c in calls]
    return {"status": "completed", "model": body["model"], "output": message, "usage": usage(result.get("usage") or {})}


def check_gemini_quota(check: Callable[[], None]) -> None:
    report = parse(run([executable("gemini"), "usage", "--json"], check=check))
    groups = report.get("command", {}).get("data", {}).get("groups", [])
    buckets = [b for g in groups if g.get("name") == "Gemini Models" for b in g.get("buckets", [])]
    if not buckets or not all((b.get("remaining_fraction") or 0) > 0 for b in buckets):
        raise PlanError("Gemini plan quota exhausted or unavailable. Check `agy usage`.")


def send(agent: Any, timeout: float) -> dict[str, Any]:
    cfg = agent.cfg
    name = cfg["provider"]
    issue = problem(cfg)
    if issue:
        raise PlanError(issue)
    if any(isinstance(msg.get("content"), list) and any(part.get("type") != "text" for part in msg["content"])
           for msg in agent.items):
        raise PlanError("Subscription CLIs support text only here. Use a text session or switch back for attachments.")
    verify(name, agent._check_cancel)
    if name == "gemini":
        check_gemini_quota(agent._check_cancel)
    body = {"model": cfg["model"], "prompt": agent.prompt, "items": agent.items, "tools": agent.tools,
            "effort": cfg.get("reasoning_effort")}
    args, data = command(name, body)
    agent._last_transport = BIN[name] + "-cli"
    agent.sending(body, "items")
    response = decode(name, run(args, data, timeout, agent._check_cancel), body)
    if response["output"]["content"]:
        agent._on_stream("response.output_text.delta", {"delta": response["output"]["content"]})
    agent._on_stream("response.output_item.done", {})
    agent._on_stream("response.completed", {})
    return response

"""Codex CLI configuration and JSONL translation for Sidecar's event log."""

from __future__ import annotations

import json
import os

MODELS = ("gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.1-terra", "gpt-6-luna", "gpt-5.4-mini", "gpt-5.3-codex")
DEFAULT_MODEL = "gpt-6.2-sol"
# Above 272,000 input tokens OpenAI doubles the rates for the whole request. Usage arrives per turn,
# not per request, so such a request could not be seen in the count. Compact well before that.
COMPACT_AT = 230_000
EFFORTS = ("low", "medium", "high", "xhigh")
CREDIT_RESTRICTION = "codex_byok_restricted_by_api_credit_promo"
CREDIT_GUIDANCE = (
    "The OpenAI organization restricts Codex API usage. ChatGPT promotional API credits do not cover Codex. "
    "For eligible direct work, submit a new OpenAI API job (provider: openai) with explicit inputs."
)


def command(executable: list[str], model: str, effort: str, resume: str) -> list[str]:
    return [
        *executable, "exec", "--json", "--skip-git-repo-check", "--strict-config",
        "--model", model, "-c", f"model_reasoning_effort={effort}",
        *(["resume", resume] if resume else []), "-",
    ]


def config(locked_paths: tuple[str, ...], external_state: str = "") -> str:
    """Generate a fresh config for this job's private CODEX_HOME. No credentials here."""
    rules = {
        ".": "write", ".sidecar": "read" if os.name == "nt" else "deny", ".git": "read", ".claude": "read",
        ".codex": "read", "AGENTS.md": "read", "CLAUDE.md": "read",
        "CLAUDE.local.md": "read", ".mcp.json": "read", "sidecar.toml": "read",
    }
    for path in locked_paths:
        # Native Windows restricted tokens support read-only paths but not
        # deny-read globs. An unsupported rule must fail closed at startup.
        path = path.replace("\\", "/")
        pattern = path.lstrip("/").removesuffix("/**")
        if not pattern or "." in pattern.split("/") or ".." in pattern.split("/"):
            raise ValueError("invalid locked path for Codex")
        if path.startswith("/") and not any(ch in pattern for ch in "*?["):
            rules.setdefault(pattern, "read")
        else:
            rules[pattern if path.startswith("/") else "**/" + pattern] = "deny"
    # An adjacent checkout puts the controller outside :workspace_roots.
    # Windows already limits everything outside this checkout to reads.
    protect = ""
    if external_state and os.name != "nt":
        protect = f'{json.dumps(external_state, ensure_ascii=False)} = "deny"\n'
    return """approval_policy = "never"
default_permissions = "sidecar"
web_search = "disabled"
""" + f"model_auto_compact_token_limit = {COMPACT_AT}" + """

[shell_environment_policy]
exclude = ["*KEY*", "*TOKEN*", "*SECRET*"]

[permissions.sidecar.filesystem]
":root" = "read"
""" + protect + """
[permissions.sidecar.filesystem.":workspace_roots"]
""" + "".join(f'{json.dumps(path)} = "{access}"\n' for path, access in rules.items())


def event(ev: dict, model: str, last_text: str, previous: dict) -> dict | None:
    """Normalize one redacted exec event. Never copy command output into a report."""
    kind = ev.get("type")
    if kind == "thread.started":
        return {"type": "system", "subtype": "init", "session_id": ev.get("thread_id"), "model": model}
    if kind == "turn.completed":
        usage = ev.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        inp, cached, out = (usage.get("input_tokens"), usage.get("cached_input_tokens", 0), usage.get("output_tokens"))
        if not all(type(v) is int and v >= 0 for v in (inp, cached, out)) or cached > inp or not (inp or out):
            return {"type": "result", "is_error": True, "result": "Codex returned no valid token usage."}
        wrote = usage.get("cache_write_input_tokens")
        if type(wrote) is not int or not 0 <= wrote <= inp - cached:
            wrote = None  # not reported, or not usable
        # exec resume reports cumulative thread totals (CLI 0.177.4).
        # Cache reads and writes are included in input. Reasoning is included in output.
        totals = {"input": inp - cached, "cache": cached, "output": out}
        delta = {k: n - previous.get(k, 0) for k, n in totals.items()}
        if min(delta.values()) < 0:
            return {"type": "result", "is_error": True, "result": "Codex session usage decreased unexpectedly."}
        # Newer models bill cache writes above plain input. If this turn's count cannot be told,
        # assume that all its uncached input was written, so the cost is never under the bill.
        write = delta["input"]
        before = previous.get("write") if previous else 0
        if wrote is not None and before is not None and wrote < before:
            wrote = None  # a total cannot fall, so neither count is usable
        if wrote is not None and before is not None:
            write = min(wrote - before, write)
        elif model.startswith("gpt-5."):
            write = 0
        totals["write"] = wrote
        return {"type": "result", "is_error": not last_text, "result": last_text or "Codex returned no report.",
                "codex_totals": totals,
                "modelUsage": {model: {"inputTokens": delta["input"] - write, "cacheReadInputTokens": delta["cache"],
                                       "cacheCreationEphemeral5mInputTokens": write,
                                       "outputTokens": delta["output"]}}}
    if kind == "error" and str(ev.get("message", "")).startswith("Reconnecting"):
        return None
    if kind in ("error", "turn.failed"):
        error = ev.get("error")
        message = error.get("message") if isinstance(error, dict) else ev.get("message") or error
        return {"type": "result", "is_error": True, "result": str(message or "Codex failed.")}
    item = ev.get("item")
    if not isinstance(item, dict):
        return None
    item_type = item.get("type")
    if kind == "item.completed" and item_type == "agent_message":
        blocks = [{"type": "text", "text": str(item.get("text") or "")}]
    elif kind == "item.started" and item_type == "command_execution":
        blocks = [{"type": "tool_use", "name": "Shell", "input": {"command": item.get("command")}}]
    elif kind == "item.completed" and item_type == "file_change":
        blocks = [{"type": "tool_use", "name": "Edit", "input": {"file_path": c["path"]}}
                  for c in item.get("changes") or [] if isinstance(c, dict) and c.get("path")]
    else:
        return None
    return {"type": "assistant", "message": {"content": blocks}}

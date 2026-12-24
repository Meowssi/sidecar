"""Sidecar: spend your own API key on queued headless jobs in one project folder.

Sidecar runs Claude Code, Codex or one OpenAI API request
once per job file in <project>/.sidecar/queue/<id>.md (format: job_template.md), with the
key only in that child's environment. It reads the events live into a step list and a
redacted per-job log (.sidecar/logs/<id>.jsonl), writes the report to .sidecar/done/ or
.sidecar/failed/, and keeps the spend in .sidecar/state.json and .sidecar/ledger.csv.
The web page (server.py, page.html) is the normal way to run it. See README.md.

Cost is measured only: tokens from the stream times the dated rates in prices.json.
The key lives only in the system keyring (`keyring` package, service "sidecar").
Sidecar never writes it to a file, prints or logs it, and redacts it from every child
output before anything is kept. Project rules come from <project>/sidecar.toml.
"""

from __future__ import annotations

import argparse
import csv
import functools
import hashlib
import io
import json
import math
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from . import codex, responses

HERE = Path(__file__).resolve().parent
# Product name in one place, so a rename touches only these lines (the page shows APP_NAME too).
APP_NAME = "Sidecar"
APP_SLUG = "sidecar"
STATE_DIR_NAME = f".{APP_SLUG}"
STATE_SUBDIRS = ("queue", "running", "done", "failed", "tmp", "logs", "history", "briefs")
CONFIG_NAME = f"{APP_SLUG}.toml"  # optional project rules file
DEFAULT_PORT = 7840

MODELS = ("opus", "sonnet", "haiku", "fable")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# These two persistent key slots predate the direct API runner.
PROVIDERS = ("claude", "codex")
RUNNERS = (*PROVIDERS, "openai")


def key_slot(provider: str) -> str:
    if provider not in RUNNERS:
        raise ValueError("provider must be claude, codex or openai")
    return "codex" if provider == "openai" else provider


KEY_NAMES = {"claude": "Anthropic", "codex": "OpenAI"}
PROVIDER_MODELS = {"claude": MODELS, "codex": codex.MODELS, "openai": responses.MODELS}
PROVIDER_EFFORTS = {"claude": EFFORTS, "codex": codex.EFFORTS, "openai": responses.EFFORTS}
DEFAULT_LANES = {"main": 2}  # sidecar.toml [lanes] replaces this
DEFAULT_PARALLEL = 3  # "jobs at once": total running jobs across all lanes (saved in state.json)
MAX_PARALLEL = 10
DEFAULT_TIMEOUT_MIN = 60.0
MAX_TIMEOUT_MIN = 240.0
MIN_JOB_BUDGET = 1.0  # below this much room under its key's cap no CLI job starts
MIN_DIRECT_BUDGET = 0.01  # the same for direct API requests, whose cost is bounded before they are sent
KILL_WAIT_S = 30  # every wait after a kill has this timeout
MAX_OUTPUT_BYTES = 8 * 1024 * 1024  # tail of a child's stdout/stderr that is kept
MAX_LOG_LINE = 200_000  # one stream event kept in the job log, after redaction
CHARGED_KEPT = 50  # run ids kept in state.json, besides those whose running/ files are still there
STEPS_KEPT = 40  # plain-words steps kept in memory per running job
SESSION_RE = re.compile(r"\A[A-Za-z0-9_-]{1,120}\Z")  # session ids and job ids
REDACTED = "[REDACTED]"
# dontAsk: only tools pre-approved by ALLOWED_TOOLS run, everything else is denied without a
# prompt (code.claude.com/docs/en/permission-modes). With CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1 the
# CLI forces the mode to default; with --permission-prompts none that denies the same calls.
DEFAULT_PERMISSION_MODE = "dontAsk"
KEYRING_SERVICE = "sidecar"  # tests use their own service name and an in-memory keyring
KEYRING_USER = "anthropic_api_key"

# Credentials that outrank ANTHROPIC_API_KEY in Claude Code's auth order; dropped
# from the child so the job is billed to the key and nothing else.
COMPETING_ENV = (
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
)

# Rule syntax (code.claude.com/docs/en/permissions): `*` matches any text and a trailing ` *`
# also matches the bare command; PowerShell rules have the same shape. Edit paths: `/x` is
# anchored to the working folder (the project folder), `x/**` and a bare file name match at any
# depth. `Edit(...)` covers Write and NotebookEdit too. Deny rules win over allow rules.
# Bash and PowerShell rules are NOT a security boundary (the docs say so): they stop honest
# mistakes and casual tricks, not a job set on getting round them. Sidecar is not a sandbox.
_SHELL_DENIED = ("git commit *", "git push *")
# Files a job must never change, whatever sidecar.toml says: git, Claude settings, every
# CLAUDE.md, MCP config (it would start a program in the next job) and the rules file itself.
_EDIT_DENIED = (
    ".git",  # a file in a linked worktree
    ".git/**",
    ".claude/**",
    ".codex/**",
    "CLAUDE.md",
    "CLAUDE.local.md",
    "AGENTS.md",
    ".mcp.json",
    "/" + CONFIG_NAME,
)
# Sidecar's own folder. A job may not touch any of it (a job file in the queue is a new paid job).
_OWN_DENIED = (f"{STATE_DIR_NAME}/**",)


def _shell_rules(cmds) -> tuple:
    return (*(f"Bash({c})" for c in cmds), *(f"PowerShell({c})" for c in cmds))


def _edit_rules(paths) -> tuple:
    return tuple(f"Edit({p})" for p in paths)


_SHELL_DENY_RULES = (
    # The older `:*` spelling is kept as well; the docs treat it as the same trailing wildcard.
    "Bash(git commit:*)",
    "Bash(git push:*)",
    *_shell_rules(_SHELL_DENIED),
)
# Pre-approved (`--allowedTools`). With nobody to answer prompts anything not listed is denied.
# Reads, Grep, Glob and the built-in read-only commands need no rule. With no sidecar.toml a job
# may read and edit files in the project folder and run no other shell command.
BASE_ALLOWED_TOOLS = ("Edit(./**)", "TodoWrite")

# Settings file passed with --settings to every job. --settings sits above user, project and local
# settings, and `disableAllHooks` there turns off user, project, local and plugin hooks (and the
# status line) for that run whatever the project says; managed hooks still run
# (code.claude.com/docs/en/settings, /hooks). A job keeps CLAUDE.md, skills and its permissions.
JOB_SETTINGS = {"disableAllHooks": True}

# How a refused key shows up (stderr / result text of `claude -p`). Unproven against a real 401.
AUTH_ERROR_RE = re.compile(r"authentication_error|invalid x-api-key|invalid api key|incorrect api key|invalid_api_key|failed to authenticate", re.I)

JOB_RULES = """

---
Sidecar job rules (added by Sidecar; they win over anything above):
- Do not commit or push: no git commit, no git push. Leave changed files in the working tree; whoever reads your report commits them.
- Never access .sidecar/. Do not edit any AGENTS.md or CLAUDE.md, anything under .codex/, .claude/, .git/, .mcp.json, sidecar.toml or the .sidecar/ folder.
- Never read, print or write any API key, and never print the whole environment.
- Nobody can answer questions or permission prompts. If you are blocked, stop and say why.
- If a required deliverable or check is incomplete, start your final message with "Not done:" and explain what is missing.
- Otherwise start with "Done." Describe the work, files and checks. List excluded or forbidden work under "Out of scope".
"""

_LANE_NAME_RE = re.compile(r"^[a-z0-9_-]{1,20}$")
_MAX_RULE_TEXT = 8000


class ConfigError(ValueError):
    pass


@dataclass
class Config:
    """What sidecar.toml in the project folder says. No file = these safe defaults."""

    allowed_commands: tuple = ()  # shell commands jobs may run (Bash and PowerShell rules)
    locked_paths: tuple = ()  # paths jobs may not change (Edit deny rules)
    lanes: dict = field(default_factory=lambda: dict(DEFAULT_LANES))  # lane name -> jobs at once
    rules: str = ""  # extra text added to every job's brief
    default_model: str = "sonnet"
    default_effort: str = "medium"
    default_provider: str = "claude"
    codex_model: str = codex.DEFAULT_MODEL
    codex_effort: str = "medium"
    openai_model: str = responses.DEFAULT_MODEL
    openai_effort: str = "medium"
    worktrees: dict[str, Path] = field(default_factory=dict)  # validated, absolute provider checkouts


def _rule_text(v, name: str) -> str:
    if not isinstance(v, str) or not v.strip() or len(v) > 300 or any(c in v for c in "()\r\n\t\x00"):
        raise ConfigError(f"each {name} entry must be one line of text without brackets: {v!r}")
    return v.strip()


def load_config(project: Path) -> Config:
    """Read <project>/sidecar.toml. A missing file gives the safe defaults; a broken one raises
    ConfigError in plain words (Sidecar refuses to start rather than guess)."""
    path = Path(project) / CONFIG_NAME
    cfg = Config()
    if not path.exists():
        return cfg
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{CONFIG_NAME} could not be read: {e}") from e
    known = {"allowed_commands", "locked_paths", "lanes", "rules", "default_model", "default_effort", "default_provider", "codex_model", "codex_effort", "openai_model", "openai_effort", "worktrees"}
    extra = set(data) - known
    if extra:
        raise ConfigError(f"{CONFIG_NAME} has unknown settings: {', '.join(sorted(extra))}")
    cmds = data.get("allowed_commands", [])
    if not isinstance(cmds, list):
        raise ConfigError("allowed_commands must be a list of commands")
    cfg.allowed_commands = tuple(_rule_text(c, "allowed_commands") for c in cmds)
    locked = data.get("locked_paths", [])
    if not isinstance(locked, list):
        raise ConfigError("locked_paths must be a list of paths")
    cfg.locked_paths = tuple(_rule_text(p, "locked_paths") for p in locked)
    if "lanes" in data:
        lanes = data["lanes"]
        if not isinstance(lanes, dict) or not lanes:
            raise ConfigError("[lanes] must name at least one lane, e.g. main = 2")
        out = {}
        for k, v in lanes.items():
            if not _LANE_NAME_RE.match(str(k)):
                raise ConfigError(f"lane names use a-z, 0-9, _ and - only: {k!r}")
            if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= 8:
                raise ConfigError(f"lane {k} must allow 1 to 8 jobs at once")
            out[str(k)] = v
        cfg.lanes = out
    rules = data.get("rules", "")
    if not isinstance(rules, str) or len(rules) > _MAX_RULE_TEXT:
        raise ConfigError(f"rules must be text of at most {_MAX_RULE_TEXT} characters")
    cfg.rules = rules.strip()
    model = str(data.get("default_model", cfg.default_model)).lower()
    if model not in MODELS:
        raise ConfigError(f"default_model must be one of {', '.join(MODELS)}")
    cfg.default_model = model
    effort = str(data.get("default_effort", cfg.default_effort)).lower()
    if effort not in EFFORTS:
        raise ConfigError(f"default_effort must be one of {', '.join(EFFORTS)}")
    cfg.default_effort = effort
    for name, choices in (("default_provider", RUNNERS), ("openai_model", responses.MODELS),
                          ("openai_effort", responses.EFFORTS), ("codex_model", codex.MODELS), ("codex_effort", codex.EFFORTS)):
        value = str(data.get(name, getattr(cfg, name))).lower()
        if value not in choices:
            raise ConfigError(f"{name} must be one of {', '.join(choices)}")
        setattr(cfg, name, value)
    cfg.worktrees = load_worktrees(Path(project), data.get("worktrees", {}))
    return cfg


def git_roots(folder: Path) -> set[Path]:
    """Read Git's registered checkout roots without inheriting repository or credential overrides."""
    git = default_cli("git")
    if not git:
        raise ConfigError("[worktrees] requires git on PATH")
    keep = {"PATH", "SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE", "TEMP", "TMP", "LOCALAPPDATA"}
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    try:
        result = subprocess.run([*git, "worktree", "list", "--porcelain", "-z"], cwd=folder,
                                env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConfigError(f"Cannot verify Git worktrees in {folder}") from exc
    return {Path(os.fsdecode(item[len(b"worktree "):])) for item in result.stdout.split(b"\0")
            if item.startswith(b"worktree ")}


def check_worktree(project: Path, target: Path) -> None:
    # Revoked registrations, missing checkouts and replacement repositories must
    # never cause a job to silently run in another directory.
    roots = {project, target}
    try:
        present = target.resolve(strict=True) == target and (target / ".git").exists()
    except (OSError, RuntimeError):
        present = False
    if not present or not roots <= git_roots(project):
        raise ConfigError(f"Expected a linked Git worktree of {project} at {target}")
    if not roots <= git_roots(target):
        raise ConfigError(f"Worktree {target} no longer belongs to {project}")


def load_worktrees(project: Path, settings: dict) -> dict[str, Path]:
    if not isinstance(settings, dict) or any(p not in RUNNERS for p in settings):
        raise ConfigError("[worktrees] accepts claude, codex and openai paths")
    if not settings:
        return {}
    project = project.resolve()
    folders = {}
    for provider, value in settings.items():
        if not isinstance(value, str) or not value.strip() or any(c in value for c in "\r\n\0"):
            raise ConfigError(f"worktrees.{provider} must be a folder path")
        try:
            target = (project / value).resolve()
        except (OSError, RuntimeError) as exc:
            raise ConfigError(f"Cannot resolve worktrees.{provider}") from exc
        for other in (project, *folders.values()):
            if target == other or target in other.parents or other in target.parents:
                raise ConfigError("[worktrees] requires separate, non-nested checkouts outside the project")
        check_worktree(project, target)
        folders[provider] = target
    return folders


def allowed_tools(cfg: Config | None = None) -> tuple:
    cfg = cfg or Config()
    return (*BASE_ALLOWED_TOOLS, *_shell_rules(cfg.allowed_commands))


def disallowed_tools(cfg: Config | None = None) -> tuple:
    cfg = cfg or Config()
    return (*_SHELL_DENY_RULES, *_edit_rules(_EDIT_DENIED), *_edit_rules(cfg.locked_paths), *_edit_rules(_OWN_DENIED))


def job_rules(cfg: Config | None = None, provider: str = "claude") -> str:
    """JOB_RULES plus the commands this project allows and its own rules text."""
    cfg = cfg or Config()
    editor = "apply_patch" if provider == "codex" else "the Edit and Write tools"
    lines = [f"- Read files before editing. Change files only with {editor}. Never use shell commands to write files."]
    if cfg.allowed_commands:
        lines.append("- Shell commands you may run (use only these commands): " + "; ".join(f"`{c}`" for c in cfg.allowed_commands) + ".")
    else:
        lines.append("- No shell commands that change anything are allowed in this project; read and edit files only.")
    if cfg.locked_paths:
        lines.append("- Locked, do not change: " + ", ".join(f"`{p}`" for p in cfg.locked_paths) + ".")
    text = JOB_RULES + "\n".join(lines) + "\n"
    if cfg.rules:
        text += "\nProject rules (from sidecar.toml):\n" + cfg.rules + "\n"
    return text


def readme_for_claude(cfg: Config | None = None) -> str:
    """What a coding session working in this project needs to queue Sidecar jobs itself."""
    cfg = cfg or Config()
    lanes = ", ".join(f"`{name}` (up to {n} at once)" for name, n in cfg.lanes.items())
    locations = "".join(f"- {p.capitalize()} runs in {folder}. Review its edits there.\n" for p, folder in cfg.worktrees.items())
    template = (HERE / "job_template.md").read_text(encoding="utf-8")
    return (
        "# Sidecar job queue (Claude Code, Codex CLI and OpenAI API)\n\n"
        "Sidecar runs Claude Code, Codex CLI or the direct OpenAI Responses API for jobs in `.sidecar/queue/`.\n"
        "Written by Sidecar each time it starts; edits here are overwritten.\n\n"
        "## How to hand over work\n\n"
        "- Write one job file per job into `.sidecar/queue/<id>.md` (id: lowercase words and dashes), whole, in one step.\n"
        "- Jobs run only after the owner clicks Start on Sidecar's page; until then they wait in the queue.\n"
        "- Each key has its own spend cap. A job waits when its key has no cap or too little left. Codex usage arrives at turn end and may exceed the cap.\n"
        "- Each job starts fresh: put everything it needs in the brief (task, files, the one check that proves it).\n"
        f"{locations}"
        "- Jobs never commit or push. Review changes in the working folder listed in each report.\n"
        "- Do not edit anything else in `.sidecar/`.\n\n"
        "## Folders\n\n"
        "- `.sidecar/queue/`: job files waiting to start (you write these).\n"
        "- `.sidecar/running/`: jobs running now.\n"
        "- `.sidecar/done/<id>.md`: report of a finished job.\n"
        "- `.sidecar/failed/<id>.md`: report of a job that stopped, was not done, or had a bad job file (the reason is at the top).\n\n"
        "## Job file format\n\n"
        "Front matter between `---` lines, then the brief. `title` is required. "
        "Choose the provider, model and effort for each job or use the project defaults. "
        "For independent work, you can run jobs in parallel using `provider: claude` on one and `provider: codex` on another. "
        "Keep edits separate when jobs share a checkout. "
        "Omit provider and model for the Settings default. A model alone selects its runner, "
        "and an OpenAI model alone runs in Codex CLI (gpt-5.4 alone: direct API). "
        f"Claude models: {', '.join(MODELS)} (default {cfg.default_model}, effort {cfg.default_effort}). "
        f"Codex models: {', '.join(codex.MODELS)} (default {cfg.codex_model}, effort {cfg.codex_effort}). "
        f"Direct OpenAI API: use `provider: openai` with {', '.join(responses.MODELS)} "
        f"(default {cfg.openai_model}, effort {cfg.openai_effort}). "
        "Supply exact comma-separated paths in `inputs` for reads and `outputs` for edits. "
        "Only listed UTF-8 files are sent, up to 32 files and 160 KB combined. Omit outputs for review. "
        "No shell, external tools or resume. Existing output folders required. "
        "Codex and direct API share the OpenAI key cap. Never switch runners to retry without permission. "
        f"`lane` ({lanes}; default `{next(iter(cfg.lanes))}`), "
        f"`timeout_min` (default {DEFAULT_TIMEOUT_MIN:g}, at most {MAX_TIMEOUT_MIN:g}) and "
        "`outputs` (comma-separated project paths the job must change) are optional.\n\n"
        "```\n" + template.strip() + "\n```\n"
    )


def setup_prompt(repo: Path, root: Path, url: str) -> str:
    """The text the page's "Get set up" button copies, for the owner to paste into a running coding
    session. Absolute paths, so it works whatever folder that session started in."""
    root = Path(root)
    return (
        f"Sidecar project: {Path(repo)}\nDashboard: {url}\n"
        "Check the workspace first. If this is the wrong project, tell me and queue nothing.\n\n"
        "As you work, decide what to delegate without waiting for me to ask. "
        "Choose the provider, model and effort per job or use the defaults. "
        "Run independent jobs in parallel when useful. Keep working.\n\n"
        f"Follow {root / 'README-for-claude.md'} and write one file per job in {root / 'queue'}. "
        "Jobs run only after I click Start. Project and key spend caps apply. "
        f"Review results in {root / 'done'} and {root / 'failed'}. Don't touch anything else in .sidecar."
    )


def write_readme_for_claude(root: Path, cfg: Config | None = None) -> None:
    try:
        atomic_write(Path(root) / "README-for-claude.md", readme_for_claude(cfg))
    except OSError:
        pass


class JobError(ValueError):
    pass


class KeyVaultError(RuntimeError):
    pass


def _finite_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


# ---------------------------------------------------------------- job files


@dataclass
class Job:
    id: str
    model: str
    effort: str
    lane: str
    title: str
    body: str
    timeout_min: float = DEFAULT_TIMEOUT_MIN
    resume: str = ""  # session id within this provider
    inputs: tuple = ()  # explicitly scoped direct API reads
    outputs: tuple = ()  # project-relative files the job promises to change (checked at the end)
    retry_outputs: tuple = ()  # a follow-up's original outputs: not checked, but Retry needs them
    provider: str = "claude"
    expected_worktree: str = ""  # a follow-up can require a folder, never select one

    def scope(self) -> str:
        return (f"timeout_min: {self.timeout_min}\noutputs: {', '.join(self.outputs)}\n"
                f"inputs: {', '.join(self.inputs)}\n"
                + (f"retry_outputs: {', '.join(self.retry_outputs)}\n" if self.retry_outputs else ""))


FRONT_KEYS = ("provider", "model", "effort", "lane", "title", "timeout_min", "resume", "inputs", "outputs")


def _meta_number(meta: dict, name: str, default):
    raw = meta.get(name)
    if raw is None or raw == "":
        return default
    try:
        v = float(raw)
    except ValueError as e:
        raise JobError(f"{name} must be a number") from e
    if not math.isfinite(v):
        raise JobError(f"{name} must be a finite number")
    return v


def parse_job(text: str, job_id: str = "", cfg: Config | None = None, default_provider: str | None = None) -> Job:
    """Read a job file. Model, effort and lane may be left out: sidecar.toml's defaults (or the
    first lane) fill them. Unknown front matter keys (an old per-job budget line too) are ignored."""
    cfg = cfg or Config()
    text = text.replace("\r\n", "\n").lstrip("\ufeff")
    if not text.startswith("---\n"):
        # A writer sometimes drops the opening ---: accept a file whose first line is a known
        # front matter key, as long as a closing --- follows.
        first = text.split("\n", 1)[0].partition(":")
        if first[1] and first[0].strip().lower() in FRONT_KEYS and "\n---" in text:
            text = "---\n" + text
        else:
            raise JobError("no front matter (the very first line must be ---)")
    close = re.compile(r"\n-{3,}[ \t]*(?=\n|\Z)").search(text, 3)
    if not close:
        raise JobError("front matter is not closed with a --- line")
    meta: dict[str, str] = {}
    for number, line in enumerate(text[4 : close.start()].split("\n"), start=2):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        k, sep, v = line.partition(":")
        if not sep:
            raise JobError(f"missing colon on front matter line {number}")
        meta[k.strip().lower()] = v.strip().strip("'\"")
    body = text[close.end() :].lstrip("\n")
    model = meta.get("model", "").lower()
    # Legacy queue files used this full name for the CLI's Sonnet alias.
    if model == "claude-sonnet-5-5":
        model = "sonnet"
    provider = meta.get("provider", "").lower()
    if not provider and model:
        provider = next((p for p in RUNNERS if model in PROVIDER_MODELS[p]), "")
    provider = provider or default_provider or cfg.default_provider
    if provider not in RUNNERS:
        raise JobError("provider must be claude, codex or openai")
    defaults = {"claude": (cfg.default_model, cfg.default_effort), "codex": (cfg.codex_model, cfg.codex_effort),
                "openai": (cfg.openai_model, cfg.openai_effort)}
    model = model or defaults[provider][0]
    effort = meta.get("effort", "").lower() or defaults[provider][1]
    lane = (meta.get("lane") or next(iter(cfg.lanes))).lower()
    title = meta.get("title", "")
    if model not in PROVIDER_MODELS[provider]:
        raise JobError(f"model must be one of {', '.join(PROVIDER_MODELS[provider])} for {provider}")
    if effort not in PROVIDER_EFFORTS[provider]:
        raise JobError(f"effort must be one of {', '.join(PROVIDER_EFFORTS[provider])} for {provider}")
    if lane not in cfg.lanes:
        raise JobError(f"lane must be one of {', '.join(cfg.lanes)}")
    if not title:
        raise JobError("title is missing")
    if not body.strip():
        raise JobError("the brief (body) is empty")
    timeout = _meta_number(meta, "timeout_min", DEFAULT_TIMEOUT_MIN)
    if not 0 < timeout <= MAX_TIMEOUT_MIN:
        raise JobError(f"timeout_min must be above 0 and at most {MAX_TIMEOUT_MIN:g}")

    def project_paths(name: str) -> tuple:
        paths = [x.strip().strip("'\"").replace("\\", "/") for x in meta.get(name, "").split(",")]
        for p in paths:
            if p.startswith("/") or ":" in p or ".." in p.split("/"):
                raise JobError(f"{name} must be paths inside the project folder: {p!r}")
        return tuple(p for p in paths if p)

    outputs = project_paths("outputs")
    inputs = tuple(x.strip().replace("\\", "/") for x in meta.get("inputs", "").split(",") if x.strip())
    if inputs and provider != "openai":
        raise JobError("inputs requires the direct runner (provider: openai)")
    resume = meta.get("resume", "")
    retry_outputs = project_paths("retry_outputs")
    if retry_outputs and not resume:  # Retry would turn it into a wider scope than this job declared
        raise JobError("retry_outputs is only for a follow-up; use outputs")
    if provider == "openai":
        if resume:
            raise JobError("OpenAI API jobs are stateless. Submit a new job with relevant context.")
        if len(set(outputs)) != len(outputs):
            raise JobError("declare each output only once")
        if any(p.startswith("/") or ":" in p or ".." in p.split("/") for p in inputs):
            raise JobError("inputs must be project-relative paths")
    if resume and (not SESSION_RE.fullmatch(resume) or resume.startswith("-")):
        raise JobError("resume must be a session id (letters, digits, - and _)")
    return Job(
        resume=resume,
        provider=provider,
        expected_worktree=meta.get("expected_worktree", ""),
        id=job_id,
        model=model,
        effort=effort,
        lane=lane,
        title=title,
        body=body,
        timeout_min=timeout,
        inputs=inputs,
        outputs=outputs,
        retry_outputs=retry_outputs,
    )


# ---------------------------------------------------------------- files


def atomic_write(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def move_job(src: Path, dest_dir: Path) -> Path:
    dest = Path(dest_dir) / Path(src).name
    os.replace(src, dest)
    return dest


LEDGER_HEADER = ["time", "id", "model", "cost_usd", "duration_s", "result"]


def _end_line(path: Path) -> None:
    """Close a line that a crash or a full disk cut short, so the next record is not joined to it."""
    if path.exists():
        with path.open("r+b") as f:
            if f.seek(0, os.SEEK_END):
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    f.write(b"\n")


def append_ledger(path: Path, job_id: str, model: str, cost: float, duration: float, result: str, when: str = "") -> None:
    path = Path(path)
    header = ",".join(LEDGER_HEADER) + "\r\n"
    new = not path.exists()
    if not new and path.stat().st_size < len(header):  # empty, or its first line was cut short
        new = header.encode().startswith(path.read_bytes())
    if not new:
        _end_line(path)
    with path.open("w" if new else "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(LEDGER_HEADER)
        w.writerow([when or datetime.now().isoformat(timespec="microseconds"), job_id, model, f"{cost:.6f}", f"{duration:.1f}", result])


def read_ledger(path: Path) -> list[dict]:
    path = Path(path)
    try:
        with path.open(encoding="utf-8", newline="") as f:
            # A row cut short by a crash or a full disk is written again whole: counting both would double it.
            return [r for r in csv.DictReader(f) if r.get("result", "?")]
    except FileNotFoundError:
        return []


def ledger_by_provider(path: Path, since: str | None = None) -> dict[str, float]:
    """The ledger records the requested model. Older Claude-only rows need no migration."""
    totals = dict.fromkeys(PROVIDERS, 0.0)
    for row in read_ledger(path):
        if since and str(row.get("time") or "") < since:
            continue
        try:
            v = float(row["cost_usd"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(v) and v >= 0:
            provider = "codex" if row.get("model") in (*codex.MODELS, *responses.MODELS) else "claude"
            totals[provider] += v
    return {p: round(n, 6) for p, n in totals.items()}


def read_tail(path: Path, limit: int = MAX_OUTPUT_BYTES) -> str:
    """The last `limit` bytes of a file as text. A cut start drops its first, partial line."""
    path = Path(path)
    if not path.exists():
        return ""
    with path.open("rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - limit))
        data = f.read()
    text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
    if size > limit:
        text = "[... earlier output cut ...]\n" + text.partition("\n")[2]
    return text


# ---------------------------------------------------------------- child process


def redact(text: str, key: str | None) -> str:
    if not text:
        return text or ""
    if key:
        text = text.replace(key, REDACTED)
    return text


def child_env(key: str, provider: str = "claude", codex_home: Path | None = None) -> dict:
    # The launcher may be in a different repository even without configured worktrees.
    drop = {*COMPETING_ENV, "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
            "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX",
            "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
            "OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY", "CODEX_HOME", "CODEX_THREAD_ID"}
    if os.environ.get("SIDECAR_LAUNCHER"):  # sidecar.cmd set these for itself, not for the jobs
        drop |= {"SIDECAR_LAUNCHER", "NODEFAULTCURRENTDIRECTORYINEXEPATH"}
    env = {k: v for k, v in os.environ.items() if k.upper() not in drop}
    env["SIDECAR_JOB"] = "1"
    if provider == "codex":
        if not codex_home:
            raise ValueError("Codex needs an isolated home")
        env["CODEX_HOME"] = str(codex_home)
        env["CODEX_API_KEY"] = key
        return env
    if provider != "claude":
        raise ValueError("unknown provider")
    env["ANTHROPIC_API_KEY"] = key
    # Claude Code strips credentials (ANTHROPIC_API_KEY included) from the Bash commands,
    # hooks and MCP servers it starts; it keeps them for its own API calls.
    # code.claude.com/docs/en/env-vars, "What the subprocess environment scrub removes".
    env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "1"
    return env


def build_command(
    claude_cmd: list[str],
    job: Job,
    room: float,
    permission_mode: str = DEFAULT_PERMISSION_MODE,
    settings_path: Path | str | None = None,
    cfg: Config | None = None,
) -> list[str]:
    # Flags from `claude --help` (v2.1.337) and code.claude.com/docs/en/headless.
    # stream-json needs --verbose with -p. The prompt goes on stdin (no Windows command-line
    # length limit). --allowedTools and --disallowedTools take lists, so they stay last.
    # --settings <file>: JOB_SETTINGS (hooks off). A file, not inline JSON, so the quotes survive
    # a claude.cmd shim. --strict-mcp-config with no --mcp-config: no job starts an MCP server
    # from .mcp.json, ~/.claude.json or a plugin.
    # --max-budget-usd is the room left under the cap when the job starts: a silent hard stop
    # inside the program in case Sidecar itself cannot stop it. It is never shown as a budget;
    # what Sidecar charges is always tokens times prices.json.
    return [
        *claude_cmd,
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",  # message_start / message_delta usage for the live cost
        *(["--resume", job.resume] if job.resume else []),
        "--model",
        job.model,
        "--effort",
        job.effort,
        "--permission-mode",
        permission_mode,
        "--permission-prompts",
        "none",
        "--max-budget-usd",
        f"{max(1, math.floor(room * 100 + 1e-9)) / 100:.2f}",
        *(["--settings", str(settings_path)] if settings_path else []),
        "--strict-mcp-config",
        "--allowedTools",
        *allowed_tools(cfg),
        "--disallowedTools",
        *disallowed_tools(cfg),
    ]


def kill_tree(proc: subprocess.Popen) -> None:
    """Kill proc and its children. Runs even when proc itself has exited."""
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=KILL_WAIT_S)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        import signal

        try:
            os.killpg(proc.pid, signal.SIGKILL)  # started with start_new_session=True
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


class WinJob:
    """A Windows Job Object with KILL_ON_JOB_CLOSE: every process in it dies when the job is
    terminated or its last handle closes, including when Sidecar itself dies."""

    _k32 = None

    def __init__(self, handle):
        self.handle = handle

    @classmethod
    def _kernel32(cls):
        if cls._k32 is None:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            k32.CreateJobObjectW.restype = ctypes.c_void_p
            k32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
            k32.SetInformationJobObject.restype = wintypes.BOOL
            k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            k32.AssignProcessToJobObject.restype = wintypes.BOOL
            k32.TerminateJobObject.argtypes = [ctypes.c_void_p, wintypes.UINT]
            k32.TerminateJobObject.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.restype = wintypes.BOOL
            cls._k32 = (ctypes, wintypes, k32)
        return cls._k32

    @classmethod
    def for_process(cls, proc: subprocess.Popen) -> "WinJob":
        if os.name != "nt":
            raise OSError("job objects are Windows only")
        ctypes, wintypes, k32 = cls._kernel32()

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in ("r", "w", "o", "rb", "wb", "ob")]

        class BASIC(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class EXTENDED(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BASIC),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        h = k32.CreateJobObjectW(None, None)
        if not h:
            raise OSError(f"CreateJobObject failed (Windows error {ctypes.get_last_error()})")
        info = EXTENDED()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = k32.SetInformationJobObject(h, 9, ctypes.byref(info), ctypes.sizeof(info))  # 9 = extended limits
        if ok:
            ok = k32.AssignProcessToJobObject(h, int(proc._handle))  # type: ignore[attr-defined]
        if not ok:
            err = ctypes.get_last_error()
            k32.CloseHandle(h)
            raise OSError(f"job object setup failed (Windows error {err})")
        return cls(h)

    def terminate(self) -> None:
        if self.handle:
            self._kernel32()[2].TerminateJobObject(self.handle, 1)

    def close(self) -> None:
        if self.handle:
            h, self.handle = self.handle, None
            self._kernel32()[2].CloseHandle(h)


def parse_result(stdout: str) -> dict | None:
    """The last `type: result` event (stream-json), else the last JSON object line."""
    stdout = (stdout or "").strip()
    if not stdout:
        return None
    candidates = [stdout] + [ln for ln in reversed(stdout.splitlines()) if ln.strip().startswith("{")]
    fallback = None
    for c in candidates:
        try:
            data = json.loads(c)
        except ValueError:
            continue
        if isinstance(data, dict):
            if data.get("type") == "result":
                return data
            fallback = fallback or data
    return fallback


REPORT_HEADERS = ("Report", "Stderr (last 40 lines)", "Your message", "Brief", "Output so far", "Output (tail)")


def split_report(text: str) -> tuple[dict, dict]:
    """A report's front matter (written by Sidecar) and its sections. Claude's own text can hold
    '## ' lines, so only Sidecar's section names split it."""
    meta: dict[str, str] = {}
    body = text
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            for line in text[4:end].splitlines():
                k, sep, v = line.partition(": ")
                if sep:
                    meta[k.strip()] = v.strip()
            body = text[end + 5 :]
    if meta.get("result") == "rejected":
        # Earlier rejections put the reason before an embedded copy of the
        # submitted file. Never parse the job's own headings as report sections.
        first = body.lstrip().partition("\n")[0]
        if first.startswith("Bad job file: bad front matter line:"):
            first = "Bad job file: missing colon in front matter"
        if first.startswith("Bad job file: "):
            meta.setdefault("reason", _short(first, 500))
        return meta, {}
    sections: dict[str, str] = {}
    name, buf, seen = "", [], set()
    for line in body.split("\n"):
        h = line[3:].strip() if line.startswith("## ") else None
        if h in REPORT_HEADERS and h not in seen and name != "Brief":
            if name:
                sections[name] = "\n".join(buf).strip()
            name, buf = h, []
            seen.add(h)
        else:
            buf.append(line)
    if name:
        sections[name] = "\n".join(buf).strip()
    if meta.get("provider") == "codex" and meta.get("result") == "fail":
        # Old reports can be explained on read without rewriting their history.
        if codex.CREDIT_RESTRICTION in sections.get("Report", ""):
            meta["reason"] = codex.CREDIT_GUIDANCE
    return meta, sections


def _short(text, n: int = 160) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "\u2026"


def describe_tool(name: str, inp) -> str:
    """One plain-words line for a tool call."""
    inp = inp if isinstance(inp, dict) else {}
    path = inp.get("file_path") or inp.get("notebook_path") or inp.get("path") or ""
    if name == "Read":
        return f"Reading {_short(path, 120)}"
    if name in ("Edit", "MultiEdit"):
        return f"Editing {_short(path, 120)}"
    if name == "Write":
        return f"Writing {_short(path, 120)}"
    if name == "NotebookEdit":
        return f"Editing notebook {_short(path, 120)}"
    if name in ("Bash", "PowerShell", "Shell"):
        return f"Running a command: {_short(inp.get('command'), 140)}"
    if name == "Grep":
        return f"Searching the code for {_short(inp.get('pattern'), 100)}"
    if name == "Glob":
        return f"Looking for files named {_short(inp.get('pattern'), 100)}"
    if name in ("Task", "Agent"):
        return f"Starting a helper: {_short(inp.get('description') or inp.get('prompt'), 120)}"
    if name == "Skill":
        return f"Reading the skill {_short(inp.get('skill') or inp.get('command'), 80)}"
    if name == "TodoWrite":
        return "Updating its to-do list"
    if name in ("WebFetch", "WebSearch"):
        return f"Looking something up online: {_short(inp.get('url') or inp.get('query'), 100)}"
    return f"Using the tool {_short(name, 60)}"


# Prices live in prices.json next to this file (dated, with its source): US dollars per million
# tokens for each of the token kinds the API bills: input, output, cache read, cache write
# (5-minute) and cache write (1-hour). Cost is always measured: tokens counted from the stream
# times these rates. A model with no listed price shows its tokens only, and for the cap its
# tokens are charged at the stated worst-case price, so the cap still stops it.
TOKEN_KEYS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")
PRICES_FILE = HERE / "prices.json"


def load_prices(path: Path = PRICES_FILE) -> dict:
    """prices.json -> {"date", "source", "models": {id: tuple of TOKEN_KEYS rates}, "aliases",
    "worst_case": tuple}. A bad or missing file raises ValueError (Sidecar will not guess prices)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"prices.json could not be read: {e}") from e

    def rates(d, name):
        if not isinstance(d, dict):
            raise ValueError(f"prices.json: {name} must list {', '.join(TOKEN_KEYS)}")
        out = []
        for k in TOKEN_KEYS:
            v = d.get(k)
            if not _finite_number(v) or v < 0:
                raise ValueError(f"prices.json: {name}.{k} must be a number of dollars per million tokens")
            out.append(float(v))
        return tuple(out)

    models = data.get("models")
    if not isinstance(models, dict) or not models:
        raise ValueError("prices.json: models is missing")
    out = {
        "date": str(data.get("date") or ""),
        "source": str(data.get("source") or ""),
        "models": {str(k).lower(): rates(v, k) for k, v in models.items()},
        "aliases": {str(k).lower(): str(v).lower() for k, v in (data.get("aliases") or {}).items()},
    }
    if not out["date"]:
        raise ValueError("prices.json: date is missing")
    wc = data.get("worst_case")
    out["worst_case"] = rates(wc, "worst_case") if wc is not None else tuple(max(m[i] for m in out["models"].values()) for i in range(len(TOKEN_KEYS)))
    return out


PRICE_TABLE = load_prices()
PRICES = PRICE_TABLE["models"]
ALIAS_PRICES = PRICE_TABLE["aliases"]
WORST_CASE = PRICE_TABLE["worst_case"]
PRICES_DATE = PRICE_TABLE["date"]


@functools.lru_cache(maxsize=256)
def price_key(model: str) -> str | None:
    """The PRICES key for a model id (a date suffix and `[1m]` are dropped), or None."""
    m = re.sub(r"\[.*?\]$", "", str(model or "").strip().lower())
    m = re.sub(r"-\d{8}$", "", m)
    m = ALIAS_PRICES.get(m, m)
    return m if m in PRICES else None


def _usage_parts(u: dict) -> dict:
    """API usage dict -> TOKEN_KEYS counts as reported, plus "cache_write", the undivided total."""

    def n(v):
        return int(v) if _finite_number(v) and v > 0 else 0

    u = u if isinstance(u, dict) else {}
    cc = u.get("cache_creation")
    cc = cc if isinstance(cc, dict) else {}
    return {
        "input": n(u.get("input_tokens")),
        "output": n(u.get("output_tokens")),
        "cache_read": n(u.get("cache_read_input_tokens")),
        "cache_write_5m": n(cc.get("ephemeral_5m_input_tokens")),
        "cache_write_1h": n(cc.get("ephemeral_1h_input_tokens")),
        "cache_write": n(u.get("cache_creation_input_tokens")),
    }


def _settle(parts: dict) -> dict:
    """TOKEN_KEYS counts. A cache write with no split counts at the 1-hour rate (the dearer one)."""
    out = {k: parts[k] for k in TOKEN_KEYS}
    out["cache_write_1h"] += max(0, parts["cache_write"] - out["cache_write_5m"] - out["cache_write_1h"])
    return out


def usage_tokens(u: dict) -> dict:
    return _settle(_usage_parts(u))


def model_usage_tokens(mu: dict) -> dict:
    """A result event's modelUsage entry -> TOKEN_KEYS counts."""
    out = dict.fromkeys(TOKEN_KEYS, 0)

    def n(v):
        return int(v) if _finite_number(v) and v > 0 else 0

    out["input"] = n(mu.get("inputTokens"))
    out["output"] = n(mu.get("outputTokens"))
    out["cache_read"] = n(mu.get("cacheReadInputTokens"))
    out["cache_write_5m"] = n(mu.get("cacheCreationEphemeral5mInputTokens"))
    out["cache_write_1h"] = n(mu.get("cacheCreationEphemeral1hInputTokens"))
    out["cache_write_1h"] += max(0, n(mu.get("cacheCreationInputTokens")) - out["cache_write_5m"] - out["cache_write_1h"])
    return out


def price_tokens(model: str, t: dict) -> float | None:
    """Dollars for these token counts at list price, or None when the model has no price."""
    k = price_key(model)
    if k is None:
        return None if any(t.get(x) for x in TOKEN_KEYS) else 0.0
    p = PRICES[k]
    return sum(t.get(x, 0) * p[i] for i, x in enumerate(TOKEN_KEYS)) / 1_000_000


def cap_price_tokens(model: str, t: dict) -> tuple[float, bool]:
    """(dollars charged against the cap, model had a price). No price: the worst-case rates."""
    c = price_tokens(model, t)
    if c is not None:
        return c, True
    return sum(t.get(x, 0) * WORST_CASE[i] for i, x in enumerate(TOKEN_KEYS)) / 1_000_000, False


def _add_tokens(total: dict, more: dict) -> None:
    for k in TOKEN_KEYS:
        total[k] += more[k]


def tokens_in(t: dict) -> int:
    """Everything the model read: fresh input plus cache reads and writes."""
    return t.get("input", 0) + t.get("cache_read", 0) + t.get("cache_write_5m", 0) + t.get("cache_write_1h", 0)


def _cached(method):
    """For StreamState readers. A worker thread feeds events while the scheduler and the page read
    totals, so take the lock, and keep the answer until the next event. Callers must not change it."""
    name = method.__name__

    @functools.wraps(method)
    def read(self):
        with self._lock:
            if name not in self._memo:
                self._memo[name] = method(self)
            return self._memo[name]

    return read


class StreamState:
    """What a job's stream-json events say so far. Fed already-redacted events.

    Token counts are kept per agent (main = "", a sub-agent = the tool_use id that started it) and
    per API message id, taking the field-wise largest value seen for that message: a reply's usage
    arrives in message_start (input), message_delta (output so far) and the assistant event.
    """

    def __init__(self):
        self.session_id = ""
        self.model = ""
        self.steps: list[tuple[float, str]] = []
        self.result: dict | None = None
        self.msgs: dict[str, dict] = {}  # message id -> {"agent", "model", "parts", "tokens"}
        self.current: dict[str, str] = {}  # agent key -> message id of its reply in progress
        self.agents: dict[str, dict] = {}  # agent key -> {"name", "type", "model"}
        self.files: list[str] = []  # paths given to Edit / Write / NotebookEdit
        self.texts: list[str] = []  # last assistant messages
        self.refused_edits: list[str] = []  # Edit / Write calls the CLI refused
        self._tool_names: dict[str, str] = {}  # tool_use id -> tool name
        self.auth_error = False
        self.events = 0
        self._lock = threading.RLock()
        self._memo: dict[str, object] = {}

    def _agent(self, key: str) -> dict:
        return self.agents.setdefault(key, {"name": "Main agent" if not key else "Helper", "type": "", "model": ""})

    def _usage(self, key: str, mid: str, model: str, usage: dict) -> None:
        rec = self.msgs.setdefault(mid, {"agent": key, "model": "", "parts": _usage_parts({}), "tokens": {}})
        if model:
            rec["model"] = model
            if not self._agent(key)["model"]:
                self._agent(key)["model"] = model
        # Largest first, split second: an early event may give a cache write with no split.
        new = _usage_parts(usage)
        rec["parts"] = {k: max(v, new[k]) for k, v in rec["parts"].items()}
        rec["tokens"] = _settle(rec["parts"])

    def feed(self, ev: dict, now: float) -> list[str]:
        with self._lock:
            self._memo.clear()
            return self._feed(ev, now)

    def _feed(self, ev: dict, now: float) -> list[str]:
        self.events += 1
        new: list[str] = []
        if not self.session_id and isinstance(ev.get("session_id"), str) and SESSION_RE.match(ev["session_id"]):
            self.session_id = ev["session_id"]
        kind, sub = ev.get("type"), ev.get("subtype")
        akey = str(ev.get("parent_tool_use_id") or "")
        helper = "Helper: " if akey else ""
        if kind == "stream_event":
            se = ev.get("event") if isinstance(ev.get("event"), dict) else {}
            if se.get("type") == "message_start" and isinstance(se.get("message"), dict):
                m = se["message"]
                mid = str(m.get("id") or f"n{self.events}")
                self.current[akey] = mid
                self._usage(akey, mid, str(m.get("model") or ""), m.get("usage") or {})
            elif se.get("type") == "message_delta" and isinstance(se.get("usage"), dict):
                mid = self.current.get(akey)
                if mid:
                    self._usage(akey, mid, "", se["usage"])
            return new
        if kind == "system" and sub == "init":
            self.model = str(ev.get("model") or self.model)
            self._agent("")["model"] = self._agent("")["model"] or self.model
            new.append("Started")
        elif kind == "system" and sub == "api_retry":
            err = str(ev.get("error") or ev.get("error_status") or "")
            if err in ("authentication_failed",) or ev.get("error_status") == 401:
                self.auth_error = True
            new.append(f"The API call failed ({_short(err, 60)}); trying again (attempt {ev.get('attempt', '?')})")
        elif kind == "assistant":
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            usage = msg.get("usage")
            if isinstance(usage, dict):
                self._usage(akey, str(msg.get("id") or f"n{self.events}"), str(msg.get("model") or ""), usage)
            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and str(block.get("text") or "").strip():
                    text = str(block["text"]).strip()
                    if not helper:
                        self.texts = (self.texts + [text[:4000]])[-6:]
                    new.append(f"{helper}Says: {_short(text, 160)}")
                elif block.get("type") == "tool_use":
                    name, inp = str(block.get("name") or ""), block.get("input")
                    if block.get("id"):
                        self._tool_names[str(block["id"])] = name
                    if name in ("Agent", "Task") and block.get("id") and isinstance(inp, dict):
                        a = self._agent(str(block["id"]))
                        a["name"] = _short(inp.get("description") or "Helper", 60)
                        a["type"] = _short(inp.get("subagent_type") or "", 40)
                    if name in ("Edit", "Write", "MultiEdit", "NotebookEdit") and isinstance(inp, dict):
                        p = inp.get("file_path") or inp.get("notebook_path")
                        if isinstance(p, str) and p not in self.files:
                            self.files.append(p)
                    new.append(helper + describe_tool(name, inp))
        elif kind == "user":
            msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
            content = msg.get("content")
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error"):
                    c = block.get("content")
                    if isinstance(c, list):
                        c = " ".join(str(x.get("text", "")) for x in c if isinstance(x, dict))
                    tname = self._tool_names.get(str(block.get("tool_use_id") or ""), "")
                    if tname in ("Edit", "Write", "MultiEdit", "NotebookEdit") and re.search(r"permission|denied|not granted|haven't granted", str(c), re.I):
                        self.refused_edits.append(tname)
                    new.append(f"{helper}A tool call was refused or failed: {_short(c, 140)}")
        elif kind == "result":
            self.result = ev
            for d in ev.get("permission_denials") or []:
                if isinstance(d, dict) and d.get("tool_name") in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
                    if d["tool_name"] not in self.refused_edits:
                        self.refused_edits.append(str(d["tool_name"]))
            new.append("Finished its turn" + (" with an error" if ev.get("is_error") else ""))
        self.steps = (self.steps + [(now, s) for s in new])[-STEPS_KEPT:]
        return new

    @_cached
    def stream_tokens(self) -> dict:
        out = dict.fromkeys(TOKEN_KEYS, 0)
        for m in self.msgs.values():
            _add_tokens(out, m["tokens"])
        return out

    def _model_usage(self) -> dict:
        mu = (self.result or {}).get("modelUsage")
        return mu if isinstance(mu, dict) and mu else {}

    @_cached
    def totals(self) -> dict:
        """Whole-job tokens: the result's modelUsage when there is one, else the stream's running count."""
        mu = self._model_usage()
        if mu:
            out = dict.fromkeys(TOKEN_KEYS, 0)
            for v in mu.values():
                if isinstance(v, dict):
                    _add_tokens(out, model_usage_tokens(v))
            return out
        return self.stream_tokens()

    @_cached
    def tokens(self) -> dict:
        """Page and report shape: tokens in (input + cache) and out, plus the parts."""
        t = self.totals()
        return {"in": tokens_in(t), "out": t["output"], **t}

    @_cached
    def counted_cost(self) -> tuple[float, bool]:
        """(dollars counted from the stream's tokens so far, every model had a price). A model with
        no price is charged at the worst-case rates, so the cap still holds."""
        total, priced = 0.0, True
        for m in self.msgs.values():
            c, ok = cap_price_tokens(m["model"] or self.model, m["tokens"])
            total += c
            priced = priced and ok
        return total, priced

    @_cached
    def job_cost(self) -> tuple[float, bool]:
        """(measured dollars for the whole run, every model had a price). The result's modelUsage
        holds every token (the stream misses some final output counts); without a result, or when
        the stream counted more, the stream's count is used. Never the program's own dollar figure."""
        counted, priced = self.counted_cost()
        mu = self._model_usage()
        if not mu:
            return counted, priced
        total, ok_all = 0.0, True
        for model, v in mu.items():
            if isinstance(v, dict):
                c, ok = cap_price_tokens(model, model_usage_tokens(v))
                total += c
                ok_all = ok_all and ok
        if total >= counted:
            return total, ok_all
        return counted, priced

    @_cached
    def agent_rows(self) -> list[dict]:
        """One row per agent from the stream, plus a "Not matched to an agent" row per model when
        the result's modelUsage holds more than the stream showed (the CLI does not stream every
        reply's final usage, so the gap cannot be split between agents honestly)."""
        rows: dict[str, dict] = {}
        for m in self.msgs.values():
            key = m["agent"]
            a = self._agent(key)
            r = rows.setdefault(key, {"name": a["name"], "type": a["type"], "model": a["model"] or m["model"] or self.model, "tokens": dict.fromkeys(TOKEN_KEYS, 0), "cost": 0.0, "priced": True})
            _add_tokens(r["tokens"], m["tokens"])
            c = price_tokens(m["model"] or self.model, m["tokens"])
            if c is None:
                r["priced"] = False
            else:
                r["cost"] += c
        for key, a in self.agents.items():  # a helper that has not replied yet still gets a row
            if key and key not in rows:
                rows[key] = {"name": a["name"], "type": a["type"], "model": a["model"], "tokens": dict.fromkeys(TOKEN_KEYS, 0), "cost": 0.0, "priced": True}
        out = []
        for key in sorted(rows, key=lambda k: (k != "", k)):
            r = rows[key]
            out.append({"name": r["name"], "type": r["type"], "model": r["model"], "in": tokens_in(r["tokens"]), "out": r["tokens"]["output"], "cost": round(r["cost"], 6) if r["priced"] else None, "main": key == ""})
        for model, v in self._model_usage().items():
            if not isinstance(v, dict):
                continue
            final = model_usage_tokens(v)
            seen = dict.fromkeys(TOKEN_KEYS, 0)
            for m in self.msgs.values():
                if price_key(m["model"] or self.model) == price_key(model) or (m["model"] or self.model) == model:
                    _add_tokens(seen, m["tokens"])
            gap = {k: max(0, final[k] - seen[k]) for k in TOKEN_KEYS}
            if any(gap.values()):
                cost = price_tokens(model, gap)
                out.append({"name": "Not matched to an agent", "type": "", "model": model, "in": tokens_in(gap), "out": gap["output"], "cost": round(cost, 6) if cost is not None else None, "main": False, "unmatched": True})
        return out


CONTINUED = "Continued the same"  # how the run_start line of a follow-up begins


def replay_log(path: Path, session: bool = False, strict: bool = False) -> StreamState:
    """Feed a Sidecar job log (`{"t": .., "e": event}` lines) through a fresh StreamState. Holds the
    last run only (each run has its own usage), or with `session` the last fresh start and every
    follow-up since. With `strict` a log that exists but cannot be read raises OSError."""
    st = StreamState()
    try:
        # newline="\n": str.splitlines would also break a record at a U+2028 inside its text.
        with Path(path).open(encoding="utf-8", errors="replace", newline="\n") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                ev = rec["e"] if isinstance(rec.get("e"), dict) else rec
                if ev.get("type") == "sidecar" and ev.get("run_start"):
                    if not (session and str(ev.get("text")).startswith(CONTINUED)):
                        st = StreamState()
                st.feed(ev, float(rec["t"]) if _finite_number(rec.get("t")) else 0.0)
    except FileNotFoundError:
        pass
    except OSError:
        if strict:
            raise
    return st


# Only the opening status is a completion signal. Later sections can describe
# checks deliberately excluded by the brief, including a "Not done" heading.
NOT_DONE_RE = re.compile(r"\A\s*(?:#{1,6}\s+)?(?:\*\*)?\s*not done\b", re.I)


class LineReader:
    """Reads whole new lines from a file another process is still writing."""

    MAX_PARTIAL = 4 * 1024 * 1024

    def __init__(self, path: Path, keys: list[str] | None = None):
        self.path = Path(path)
        self.pos = 0
        self.partial = b""
        self.keys = keys if keys is not None else []

    def read(self, final: bool = False) -> list[bytes]:
        try:
            with self.path.open("rb") as f:
                f.seek(self.pos)
                data = f.read()
                self.pos = f.tell()
        except OSError:
            data = b""
        buf = self.partial + data
        lines = buf.split(b"\n")
        self.partial = lines.pop()
        if final and self.partial:
            lines.append(self.partial)
            self.partial = b""
        elif len(self.partial) > self.MAX_PARTIAL:  # an endless line: pass most of it on, keep the end
            for k in self.keys:  # redact the whole buffer first; a key still being written sits in the kept 4 KB
                self.partial = self.partial.replace(k.encode("utf-8"), REDACTED.encode("utf-8"))
            lines.append(self.partial[:-4096])
            self.partial = self.partial[-4096:]
        return lines


@dataclass
class Run:
    job: Job
    path: Path
    started: float
    run_id: str  # one per run (retries reuse the job id), so a run is charged once even across a crash
    cwd: Path
    room: float  # room under the cap at start: only the program's silent --max-budget-usd stop
    proc: subprocess.Popen | None = None
    thread: threading.Thread | None = None
    outcome: str = ""  # exit | timeout | error | killed
    returncode: int | None = None
    stdout: str = ""  # redacted
    stderr: str = ""  # redacted
    killed: bool = False
    jobobj: WinJob | None = None
    launched: bool = False  # claude was started (it may have spent)
    charged: bool = False  # its cost is in the ledger
    stopped_by_user: bool = False
    stopped_for_cap: bool = False  # its key's cap was reached, lowered or removed
    request: responses.Request | None = field(default=None, repr=False)
    reserved: float = 0.0
    codex_message: str = ""
    codex_thread: str = ""
    previous_usage: dict = field(default_factory=dict)
    key: str = field(default="", repr=False)  # the key this job was started with (redacted even after a key change)
    live: StreamState = field(default_factory=StreamState)
    brief: str = ""  # the original brief (a continuation's body is only the new message)
    old_brief: str | None = None  # the saved brief of the earlier report with this id
    no_room: bool = False  # a direct request that did not fit under the cap; never sent
    history: str = ""  # path of the earlier report a continuation or retry replaced
    outputs_before: dict = field(default_factory=dict)  # job `outputs:` path -> its fingerprint at start
    outputs_after: dict = field(default_factory=dict)  # the same, once the program has ended


UNREADABLE = "unreadable"


def _fingerprint(p: Path, contents: bool = True) -> str | tuple | None:
    """What a declared output holds (None: missing). A file is (digest, date, size). Its digest is
    empty when its contents are not Sidecar's to read (`contents` False, or a hard link)."""
    try:
        info = p.stat()
        if stat.S_ISDIR(info.st_mode):
            return f"folder {info.st_mtime_ns}"
        if not stat.S_ISREG(info.st_mode):  # opening a pipe or a device could block the scheduler
            return UNREADABLE
        digest = ""
        if contents and info.st_nlink == 1:  # a hard link may be another name for a private file
            with p.open("rb") as f:
                digest = hashlib.file_digest(f, "sha256").hexdigest()
        return digest, info.st_mtime_ns, info.st_size
    except FileNotFoundError:
        return None
    except OSError:
        return UNREADABLE


def _same_print(a, b) -> bool:
    """A changed date alone is not a changed file, unless the date and size are all there is."""
    if isinstance(a, tuple) and isinstance(b, tuple):
        return a[0] == b[0] if a[0] and b[0] else a[1:] == b[1:]
    return a == b


def upper_first(text: str) -> str:
    return text[:1].upper() + text[1:]


def _least_room(provider: str) -> float:
    return MIN_DIRECT_BUDGET if provider == "openai" else MIN_JOB_BUDGET


# Plain words for each result, for the page and the reports.
RESULT_WORDS = {
    "pass": "Finished",
    "not_done": "Not done",
    "fail": "The job did not succeed",
    "timeout": "Ran past its time limit and was stopped",
    "killed": "Stopped because Sidecar was quit",
    "stopped": "Stopped by you",
    "cap_lowered": "Stopped: the spend cap was reached",
    "error": "Sidecar could not run it",
    "auth_error": "The API key was refused",
    "interrupted": "Sidecar closed while it was running",
    "rejected": "The job file was not valid",
}
SUBTYPE_WORDS = {
    "error_max_budget_usd": "it hit the safety stop: the room that was left under the spend cap when it started",
    "error_max_turns": "it ran out of turns",
    "error_during_execution": "something broke while it worked",
}


def _state_number(v, default):
    if not _finite_number(v) or v < 0:
        return default
    return float(v)


# ---------------------------------------------------------------- sidecar


@dataclass
class Sidecar:
    root: Path  # <project>/.sidecar
    repo: Path  # the project folder jobs run in
    claude_cmd: list[str]
    api_key: str = field(repr=False)
    caps: dict | None = None  # sets key caps; None keeps the saved ones (no default: the user types them)
    cfg: Config | None = None  # sidecar.toml; None reads it from the project folder
    permission_mode: str = DEFAULT_PERMISSION_MODE
    started: bool = True  # the page creates Sidecar with False; nothing runs until Start
    running: dict = field(default_factory=dict)
    paused: bool = False
    cap_reached: bool = False
    waiting_room: bool = False  # under the cap, but running jobs hold the rest of it; clears each tick
    message: str = ""
    codex_cmd: list[str] = field(default_factory=lambda: default_cli("codex"))
    openai_key: str = field(default="", repr=False)
    refused: set[str] = field(default_factory=set)

    def __post_init__(self):
        self.root = Path(self.root)
        self.repo = Path(self.repo).resolve()
        self.worktree_errors: dict[str, str] = {}
        if self.cfg is None:
            self.cfg = load_config(self.repo)
        self.dirs = {"root": self.root}
        for name in STATE_SUBDIRS:
            self.dirs[name] = self.root / name
            self.dirs[name].mkdir(parents=True, exist_ok=True)
        self.ledger = self.root / "ledger.csv"
        self.usage_file = self.root / "usage.jsonl"
        self._keys = sorted((key for key in (self.api_key, self.openai_key) if key), key=len, reverse=True)
        self.activity: list[dict] = []  # newest last
        self._reports: dict[str, tuple] = {}  # report path -> (mtime and size, its row for the page)
        self._lock = threading.RLock()
        self._ended: dict[str, tuple] = {}  # job id -> run id and its running/ files, kept until its charge is saved
        self._replays: dict[str, StreamState] = {}  # logs already read for jobs still to be recovered
        self._unwritten: dict[str, tuple] = {}  # job id -> its report's path and text, while that write fails
        self._no_room: dict[str, tuple[int, float]] = {}  # queued direct job id -> its file's time and the room it did not fit
        self._told: set[str] = set()  # recovery problems already logged
        self._unsaved = False  # a charge is counted here but not in state.json yet
        self.state = self._load_state()
        self._unchecked = bool(self.state["pending"])  # a crash may have come after writing these
        if self.caps is not None:
            self.state["key_caps"].update({p: float(v) for p, v in self.caps.items()})
            self._begin_count()
        if self.total_cap is not None or self.state["count_since"]:
            recorded = ledger_by_provider(self.ledger, self.state["count_since"])
            for p in PROVIDERS:
                self.state["key_spent"][p] = max(self.state["key_spent"][p], recorded[p])
            self.state["spent"] = max(self.state["spent"], round(sum(self.state["key_spent"].values()), 6))
        self.job_settings = self.root / "job-settings.json"
        atomic_write(self.job_settings, json.dumps(JOB_SETTINGS) + "\n")
        write_readme_for_claude(self.root, self.cfg)
        for side in self.dirs["running"].glob("*.run.json"):
            if not (self.dirs["running"] / f"{side.name[: -len('.run.json')]}.md").exists():
                side.unlink(missing_ok=True)
        # Jobs a crash left behind. Nothing starts until every one of them is counted.
        self._unrecovered = {f.stem for f in self.dirs["running"].glob("*.md")}
        self._recover_running()
        for f in self.dirs["tmp"].iterdir():  # raw output left by a crash
            self._remove_raw(f)
        self.save_state()

    # ---- state
    def _load_state(self) -> dict:
        p = self.root / "state.json"
        raw: object = {}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            raw = {}  # a file that cannot be read raises instead: saving defaults over it would lose the caps
        if not isinstance(raw, dict):
            raw = {}
        since = raw.get("count_since") if isinstance(raw.get("count_since"), str) else None
        key_caps = raw.get("key_caps") if isinstance(raw.get("key_caps"), dict) else {}
        key_caps = {p: _state_number(key_caps.get(p), None) or None for p in PROVIDERS}
        old_cap = _state_number(raw.get("cap"), None)  # earlier versions: one total, with optional key caps inside it
        if "cap" in raw and not old_cap:
            key_caps, since = dict.fromkeys(PROVIDERS), None  # nothing could start without that total
        elif old_cap and not any(key_caps.values()):
            provider = raw.get("provider") if raw.get("provider") in RUNNERS else self.cfg.default_provider
            key_caps[key_slot(provider)] = old_cap
        elif old_cap:
            key_caps = {p: v and min(v, old_cap) for p, v in key_caps.items()}
        counting = bool(since or any(key_caps.values()))
        key_spent = raw.get("key_spent") if counting and isinstance(raw.get("key_spent"), dict) else {}
        charged = raw.get("charged") if isinstance(raw.get("charged"), list) else []
        pending = raw.get("pending") if isinstance(raw.get("pending"), list) else []
        par = raw.get("parallel")
        if not (isinstance(par, int) and not isinstance(par, bool) and 1 <= par <= MAX_PARALLEL):
            par = DEFAULT_PARALLEL
        return {
            # Charged runs whose ledger row or usage record is not written yet.
            "pending": [p for p in pending if isinstance(p, dict)
                        and (p.get("row") is None or isinstance(p["row"], list) and len(p["row"]) == 6)
                        and (p.get("usage") is None or isinstance(p["usage"], dict))],
            "charged": [c for c in charged if isinstance(c, str)],
            "parallel": par,
            "provider": raw.get("provider") if raw.get("provider") in RUNNERS else None,
            "key_caps": key_caps,
            "unconfirmed": _state_number(raw.get("unconfirmed"), 0.0) if counting else 0.0,
            "key_spent": {p: _state_number(key_spent.get(p), 0.0) for p in PROVIDERS},
            "count_since": since,
            "spent": _state_number(raw.get("spent"), 0.0) if counting else 0.0,
        }

    def save_state(self) -> None:
        keys = ("count_since", "spent", "parallel", "provider", "key_caps", "key_spent", "unconfirmed", "charged", "pending")
        with self._lock:
            keep = {k: self.state.get(k) for k in keys}
            atomic_write(self.root / "state.json", json.dumps(keep, indent=2) + "\n")
            self._unsaved = False
            self._clear_ended()

    def _clear_ended(self) -> None:
        """Remove the running/ files of charged runs. Until the charge is saved they are its only
        lasting record: a restart counts the run again from them."""
        if self._unsaved:
            return
        for job_id, (_, *paths) in list(self._ended.items()):
            if job_id in self._unwritten:
                continue  # after a restart they are all that is left to make a report from
            try:
                for p in paths:
                    p.unlink(missing_ok=True)
                del self._ended[job_id]
            except OSError:
                pass  # held open by another program; the next tick tries again

    def redact(self, text: str) -> str:
        for k in self._keys:
            text = redact(text, k)
        return text or ""

    @property
    def default_provider(self) -> str:
        return self.state["provider"] or self.cfg.default_provider

    def set_provider(self, provider: str) -> None:
        if provider not in RUNNERS:
            raise ValueError("provider must be claude, codex or openai")
        self.state["provider"] = provider
        self.save_state()

    def key_for(self, provider: str) -> str:
        if provider not in RUNNERS:
            raise ValueError("provider must be claude, codex or openai")
        return self.openai_key if key_slot(provider) == "codex" else self.api_key

    def provider_block(self, provider: str) -> str:
        if not self.key_for(provider):
            return f"Save a key for {provider} in Settings."
        if key_slot(provider) in self.refused:
            name = "OpenAI" if key_slot(provider) == "codex" else "Anthropic"
            return f"The {name} key was refused. Replace it in Settings."
        return ""

    def has_key(self) -> bool:
        return any(self.key_for(p) for p in PROVIDERS)

    def set_key(self, key: str | None, provider: str = "claude") -> None:
        """New key for future jobs. Running jobs retain their original key."""
        provider = key_slot(provider)
        if provider == "codex":
            self.openai_key = key or ""
        else:
            self.api_key = key or ""
        self.refused.discard(provider)
        if key and key not in self._keys:
            self._keys = sorted([*self._keys, key], key=len, reverse=True)

    @property
    def total_cap(self) -> float | None:
        """The key caps added up, for the page. Each cap is enforced on its own key."""
        caps = [c for c in self.state["key_caps"].values() if c is not None]
        return round(sum(caps), 2) if caps else None

    def usable_keys(self) -> list[str]:
        """The keys that jobs can run on: saved, and with a cap."""
        return [p for p in PROVIDERS if self.state["key_caps"][p] is not None and self.key_for(p)]

    def _begin_count(self) -> None:
        if not self.state["count_since"]:
            self.state["count_since"] = datetime.now().isoformat(timespec="microseconds")

    def set_key_cap(self, provider: str, amount: float | None) -> None:
        """The most this project may spend on a key. None: jobs on that key stop and wait. The count stays."""
        if provider not in RUNNERS:
            raise ValueError("provider must be claude, codex or openai")
        provider = key_slot(provider)
        if amount is not None and not (isinstance(amount, (int, float)) and not isinstance(amount, bool)
                                       and 0.01 <= amount <= 1_000_000 and amount == round(amount, 2)):
            raise ValueError("enter a cap between $0.01 and $1,000,000 with at most two decimal places")
        with self._lock:
            self.state["key_caps"][provider] = amount
            self._no_room.clear()
            self._begin_count()
            self.save_state()
            self._cap_check()
        self.log(f"{KEY_NAMES[provider]} spend cap " + ("removed" if amount is None else f"set to ${amount:.2f}"))

    def start_fresh(self, unconfirmed: float = 0.0) -> str:
        """Count spend from $0 again and move finished jobs out of the list. Caps, queued jobs, the
        ledger and every report are kept. `unconfirmed`: the missing usage the user agreed to release."""
        if self.state["unconfirmed"] > unconfirmed + 1e-6 and not self.running:
            raise ValueError(f"${self.state['unconfirmed']:.2f} is held for missing OpenAI usage. Check billing, then start fresh again.")
        if self.running:
            raise ValueError("Wait for running jobs to finish, or stop them, then start fresh.")
        self._clear_ended()
        if self._unrecovered or self._unwritten or self._unsaved or self._ended:
            # Its files would bring the job back into the list after a restart.
            raise ValueError("Another program holds a finished job's files. Close it, then start fresh.")
        if not all(self._own_folder(name) for name in ("done", "failed", "history")):
            raise ValueError("Restore this project's .sidecar folders without links, then start fresh.")
        with self._lock:
            before = dict(self.state)
            self.state.update(count_since=datetime.now().isoformat(timespec="microseconds"), spent=0.0,
                              key_spent=dict.fromkeys(PROVIDERS, 0.0), unconfirmed=0.0)
            try:
                self.save_state()
            except OSError:
                self.state = before
                raise ValueError("Could not save. Nothing was reset. Try again.") from None
            moved = held = 0
            for job_id in {f.stem for folder in ("done", "failed") for f in self.dirs[folder].glob("*.md")}:
                try:
                    self._archive_reports(job_id)
                    moved += 1
                except OSError:
                    held += 1
            self.activity.clear()
            self._no_room.clear()
            self._cap_check()
        text = f"Started fresh: counts are at $0 and {moved} finished job{'' if moved == 1 else 's'} moved to .sidecar/history"
        self.log(text + (f". {held} could not be moved because another program holds them; start fresh again later" if held else ""))
        return self.message

    def set_parallel(self, n) -> None:
        """Jobs at once: a total cap on running jobs across all lanes (lane limits still apply).
        Lowering it never stops running jobs; new ones wait until the count is under it."""
        if not (isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= MAX_PARALLEL):
            raise ValueError(f"jobs at once must be a whole number from 1 to {MAX_PARALLEL}")
        with self._lock:
            self.state["parallel"] = n
            self.save_state()
        self.log(f"Jobs at once set to {n}")

    def note(self, job_id: str, title: str, text: str) -> None:
        """One line in the combined activity list."""
        self.activity.append({"t": time.time(), "id": job_id, "title": self.redact(title), "text": self.redact(text)})
        if len(self.activity) > 600:
            del self.activity[:100]

    def log(self, msg: str) -> None:
        msg = self.redact(msg)
        self.message = msg
        self.note("", APP_NAME, msg)
        try:
            with (self.root / "sidecar.log").open("a", encoding="utf-8") as f:
                f.write(f"{datetime.now().isoformat(timespec='seconds')} {msg}\n")
        except OSError:
            pass

    def log_path(self, job_id: str) -> Path:
        return self.dirs["logs"] / f"{job_id}.jsonl"

    @staticmethod
    def _log_line(event: dict) -> str:
        line = json.dumps({"t": round(time.time(), 3), "e": event}, ensure_ascii=False)
        if len(line) > MAX_LOG_LINE:
            cut = {"type": event.get("type", "raw"), "subtype": event.get("subtype"), "text": f"[event cut: {len(line)} characters]", "head": line[: MAX_LOG_LINE // 2]}
            if event.get("type") == "result" and event.get("modelUsage"):
                cut["modelUsage"] = event["modelUsage"]
            if event.get("codex_totals"):
                cut["codex_totals"] = event["codex_totals"]
            line = json.dumps({"t": round(time.time(), 3), "e": cut}, ensure_ascii=False)
        return line + "\n"

    def _append_log(self, job_id: str, lines: list[str]) -> None:
        with self.log_path(job_id).open("a", encoding="utf-8", newline="\n") as f:
            f.writelines(lines)

    def write_log(self, job_id: str, event: dict) -> None:
        """Append one already-redacted event to the job's log, with the time."""
        self._append_log(job_id, [self._log_line(event)])

    def _sidecar(self, job_id: str) -> Path:
        """Crash-recovery note next to a running job: its session id and first brief."""
        return self.dirs["running"] / f"{job_id}.run.json"

    def _recover_running(self) -> None:
        for job_id in sorted(self._unrecovered):
            f = self.dirs["running"] / f"{job_id}.md"
            try:
                try:
                    f.stat()  # not exists(): that also says no when the file cannot be reached
                except FileNotFoundError:
                    pass  # someone removed it by hand
                else:
                    self._recover_run(f)
                self._unrecovered.discard(job_id)
                self._replays.pop(job_id, None)
            except OSError as e:
                # Charging what could be read would lose the rest for good.
                text = f"{job_id}: could not read what this job spent ({type(e).__name__}). No job starts until its files are free"
                if text not in self._told:
                    self._told.add(text)
                    self.log(text)

    def _recover_run(self, f: Path) -> None:
        """Charge a job that a crash left in running/. Raises OSError, with nothing charged, if a file is held."""
        side = self._sidecar(f.stem)
        info: dict = {}
        try:
            loaded = json.loads(side.read_text(encoding="utf-8"))
            info = loaded if isinstance(loaded, dict) else {}
        except (FileNotFoundError, ValueError):
            info = {}
        run_id = info.get("run_id") if isinstance(info.get("run_id"), str) else ""
        # An older version noted no id. This one stays the same for as long as the file does.
        run_id = run_id or f"{f.stem}-{f.stat().st_mtime_ns}"
        charged = run_id in self.state["charged"]
        if charged and self.report_path(f.stem):  # it had finished; only the cleanup was left
            self._ended[f.stem] = (run_id, f, side)
            self._clear_ended()
            return
        sid = info.get("session_id") if isinstance(info.get("session_id"), str) and SESSION_RE.match(info.get("session_id") or "") else ""
        # Charge what its log's tokens show (measured, never estimated).
        st = self._replays.get(f.stem)
        if st is None:  # read once, however often a held file makes this try again
            st = self._replays[f.stem] = replay_log(self.log_path(f.stem), strict=True)
        sid = sid or st.session_id
        cost, priced = st.job_cost()
        how = "counted from tokens; the log may be incomplete" + ("" if priced else "; a model had no listed price, so the worst-case price was used")
        body = f.read_text(encoding="utf-8", errors="replace")
        job = None
        try:
            job = parse_job(body, f.stem, self.cfg, info.get("provider") or self.default_provider)
            title, model, effort, lane, brief = job.title, job.model, job.effort, job.lane, (info.get("brief") or job.body)
        except JobError:
            title, model, effort, lane, brief = f.stem, "?", "", "", body
        cwd = info.get("worktree", self.repo)
        hold = 0.0
        model, effort = info.get("model", model), info.get("effort", effort)
        provider = info.get("provider")
        if provider not in RUNNERS:
            provider = job.provider if job else ("codex" if model in (*codex.MODELS, *responses.MODELS) else "claude")
        if provider in ("codex", "openai") and not (st.result or {}).get("modelUsage"):
            how = "OpenAI usage was unavailable. Charges may be missing"
            if provider == "openai":
                hold = _state_number(info.get("reserved"), 0.0)
        scope = info.get("scope") if isinstance(info.get("scope"), str) else (job.scope() if job else "")
        if provider == "codex" and st.result and isinstance(st.result.get("codex_totals"), dict) and st.session_id:
            # Codex counts a whole thread, so a follow-up must subtract this turn too.
            atomic_write(self.codex_home(f.stem) / f"usage-{st.session_id}.json", json.dumps(st.result["codex_totals"]))
        # From the log, redacted when written. The raw output may hold a key replaced since.
        out_tail = "\n\n".join(st.texts)[-4000:]
        report = (
            f"---\nid: {f.stem}\ntitle: {title}\nprovider: {provider}\nworktree: {cwd}\nmodel: {model}\neffort: {effort}\nlane: {lane}\nresult: interrupted\n"
            f"{scope}cost_usd: {cost:.4f} ({how}, Sidecar stopped mid-run)\nsession_id: {sid}\n"
            f"finished: {datetime.now().isoformat(timespec='seconds')}\n---\n\n## Report\n\n"
            f"Sidecar stopped while this job ran (crash or window closed). Charged ${cost:.4f} ({how}).\n"
            "Check the working tree for half-done changes. "
            + ("Continue picks up the same session.\n\n" if sid else "It has no session id, so Retry starts it over.\n\n")
            + (f"## Output so far\n\n{out_tail}\n\n" if out_tail.strip() else "")
            + "## Brief\n\n"
            + self.redact(str(brief))
        )
        finished = self.job_info(f.stem)  # it had ended and lacked only the charge
        result, duration = "interrupted", 0.0
        if finished:
            result = finished["meta"].get("result") or result
            try:  # the report has the full measure even if the log could not be written
                reported = _state_number(float(finished["meta"].get("cost_usd", "0").split()[0]), 0.0)
                cost = reported if reported > cost + 0.0001 else cost  # it is rounded to 4 decimals
                if reported:
                    hold = 0.0  # so its usage did arrive
            except (ValueError, IndexError):
                pass
            try:
                duration = _state_number(float(finished["meta"].get("duration_s", 0)), 0.0)
            except ValueError:
                pass
        elif charged:  # only its report was missing
            self._write_report(f.stem, "failed", self.redact(report))
            self._ended[f.stem] = (run_id, f, side)
            self._clear_ended()
            return
        else:
            atomic_write(self.dirs["failed"] / f.name, self.redact(report))
        self.state["unconfirmed"] += hold
        self._charge(run_id, f.stem, title, provider, model, result, duration, st, cost, priced, how)
        self.log(f"{f.stem}: left in running/ by an earlier run, {'already finished' if finished else 'moved to failed/'}, charged ${cost:.2f} ({how})")

    # ---- money
    @property
    def spent(self) -> float:
        return float(self.state["spent"])

    def run_cost(self, run: Run) -> tuple[float, str]:
        """(dollars this run has spent so far, how it was found). Always measured: tokens so far x
        prices.json ($0 before the first reply arrives). "counted": every model had a price.
        "worst_case": a model had no listed price, so its tokens count at the worst-case price."""
        cost, priced = run.live.job_cost()
        return cost, ("counted" if priced else "worst_case")

    def _add_spend(self, provider: str, cost: float) -> None:
        self.state["spent"] = round(self.spent + cost, 6)
        counts = self.state["key_spent"]
        provider = key_slot(provider)
        counts[provider] = round(counts[provider] + cost, 6)

    def _charge(self, run_id: str, job_id: str, title: str, provider: str, model: str, result: str,
                duration: float, live: StreamState, cost: float, priced: bool, note: str) -> None:
        """Count a run's cost toward the caps, then list it in the ledger and the usage file. The
        count and the run id are saved in one write, so a crash neither loses nor repeats a charge.
        The run's files leave running/ once that write succeeds.
        Never raises: a ledger that another program holds open must not hide spend from the caps."""
        now = datetime.now().isoformat(timespec="microseconds")
        usage = {"time": now, "id": job_id, "title": self.redact(title), "provider": provider, "model": model,
                 "cost": round(cost, 6), "priced": priced, "cost_source": "counted" if priced else "worst_case", "cost_note": note,
                 "result": result, "tokens": live.tokens(), "agents": live.agent_rows(), "duration_s": round(duration, 1)}
        with self._lock:
            self._add_spend(provider, cost)
            self.state["pending"].append({"row": [job_id, model, cost, duration, result, now], "usage": usage})
            self._ended[job_id] = (run_id, self.dirs["running"] / f"{job_id}.md", self._sidecar(job_id))
            charged = [*self.state["charged"], run_id]
            if not self._unrecovered:  # else a file still to be checked may need an older id
                needed = {e[0] for e in self._ended.values()}
                charged = [c for c in charged[:-CHARGED_KEPT] if c in needed] + charged[-CHARGED_KEPT:]
            self.state["charged"] = charged
            self._unsaved = True
            try:
                self.save_state()
            except OSError as e:
                self.log(f"{job_id}: could not save the spend count ({type(e).__name__}); trying again every second")
                return
            if not self._write_records():
                self.log(f"{job_id}: ledger.csv or usage.jsonl is in use or not writable. The cost counts toward the cap; its record is added when the file is free")

    def _write_records(self) -> bool:
        """Write the ledger rows and usage records still owed. They wait in state.json until then."""
        pending = self.state["pending"]
        if not pending:
            return True
        if self._unsaved:
            return False  # a restart would count the run again and list it twice
        if self._unchecked:
            try:
                self._skip_written_records()
            except OSError:
                return False
            self._unchecked = False
        ok, wrote = True, False
        before = self._record_sizes()
        for p in pending:
            try:
                if p.get("row"):
                    append_ledger(self.ledger, *p["row"])
                    p["row"], wrote = None, True
                if p.get("usage"):
                    _end_line(self.usage_file)
                    with self.usage_file.open("a", encoding="utf-8", newline="\n") as f:
                        f.write(json.dumps(p["usage"]) + "\n")
                    p["usage"], wrote = None, True
            except OSError:
                ok = False
        if not ok and self._record_sizes() != before:
            self._unchecked = True  # a write that failed may still have landed: look before adding it again
        self.state["pending"] = [p for p in pending if p.get("row") or p.get("usage")]
        if wrote:
            try:
                self.save_state()
            except OSError:
                pass  # a restart finds them already written
        return ok

    def _record_sizes(self) -> list[int]:
        sizes = []
        for p in (self.ledger, self.usage_file):
            try:
                sizes.append(p.stat().st_size)
            except OSError:
                sizes.append(0)
        return sizes

    def _skip_written_records(self) -> None:
        """After a crash between writing a record and saving that it was written. Raises OSError
        while a file cannot be read: appending without this check could list a run twice."""
        rows = {(r.get("time"), r.get("id")) for r in read_ledger(self.ledger)}
        used = set()
        try:
            lines = self.usage_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            lines = []
        for line in lines:
            try:
                u = json.loads(line)
                used.add((u["time"], u["id"]))
            except (ValueError, KeyError, TypeError):
                continue
        for p in self.state["pending"]:
            if p.get("row") and (p["row"][5], p["row"][0]) in rows:
                p["row"] = None
            if p.get("usage") and (p["usage"].get("time"), p["usage"].get("id")) in used:
                p["usage"] = None

    def live_cost(self, provider: str | None = None) -> float:
        """What the running jobs have spent so far (not yet in self.spent)."""
        return sum(self.run_cost(r)[0] for r in self.running.values()
                   if not r.charged and (provider is None or key_slot(r.job.provider) == key_slot(provider)))

    def key_room(self, provider: str) -> float:
        """Left under this key's cap after measured spend. No cap means nothing may run: 0."""
        provider = key_slot(provider)
        cap = self.state["key_caps"][provider]
        if cap is None:
            return 0.0
        return round(cap - self.state["key_spent"][provider] - self.live_cost(provider), 6)

    def reserved(self, provider: str | None = None) -> float:
        """Unreported part of the upper bounds on direct requests already dispatched."""
        hold = self.state["unconfirmed"] if provider is None or key_slot(provider) == "codex" else 0.0
        return hold + sum(max(0, r.reserved - self.run_cost(r)[0]) for r in self.running.values()
                   if r.reserved and not r.charged and (provider is None or key_slot(r.job.provider) == key_slot(provider)))

    def _room(self, provider: str) -> float:
        """Left under this key's cap after measured spend and reservations. Each running job is read
        once: its cost can move from reserved to measured between two reads."""
        slot = key_slot(provider)
        room = (self.state["key_caps"][slot] or 0.0) - self.state["key_spent"][slot]
        if slot == "codex":
            room -= self.state["unconfirmed"]
        for r in self.running.values():
            if not r.charged and key_slot(r.job.provider) == slot:
                room -= max(r.reserved, self.run_cost(r)[0])
        return round(room, 6)

    def budget_wait(self, job: Job) -> str:
        # Protect direct snapshots against declared writers in the same checkout.
        for run in self.running.values():
            other = run.job
            if "openai" not in (job.provider, other.provider) or run.cwd != self.worktree(job.provider):
                continue
            for writer, reader in ((job, other), (other, job)):
                writes = {Path(p).as_posix().casefold() for p in (*writer.outputs, *writer.retry_outputs)}
                if writes.intersection(Path(p).as_posix().casefold() for p in (*reader.inputs, *reader.outputs)):
                    return "Waiting for another job using the same files."
        slot = key_slot(job.provider)
        if self.state["key_caps"][slot] is None:
            return f"Set the {KEY_NAMES[slot]} cap in Settings to run this job."
        same = [r for r in self.running.values() if key_slot(r.job.provider) == slot]
        # A Codex turn is not bounded by a CLI dollar limit. Do not promise its
        # remaining allowance to a second OpenAI job before the turn reports.
        if slot == "codex" and same and (job.provider == "codex" or any(r.job.provider == "codex" for r in same)):
            return "Waiting for OpenAI usage from the current job."
        least = _least_room(job.provider)
        if self._room(slot) >= least:
            return ""
        if self.reserved(slot):
            if self.state["unconfirmed"] and not same:
                return "Missing OpenAI usage is holding funds. Review the reservation in Settings."
            return "Waiting for reserved API spend to settle."
        left = f"less than ${least:g} is left under the {KEY_NAMES[slot]} cap"
        if same:
            return f"Waiting: {left} while its jobs run."
        return f"{upper_first(left)}. Raise the cap or start fresh in Settings."

    def _cap_check(self) -> None:
        """Stop the jobs of every key that has reached its cap."""
        victims = []
        with self._lock:
            # Missing OpenAI usage may be real spend, so it holds part of that key's cap.
            lost = {"claude": 0.0, "codex": self.state["unconfirmed"]}
            for run in self.running.values():
                slot = key_slot(run.job.provider)
                room = self.key_room(slot)
                if not run.killed and (room <= lost[slot] or (run.reserved and self.reserved(slot) > room + 1e-6)):
                    run.stopped_for_cap = run.killed = True
                    victims.append(run)
            busy = {key_slot(r.job.provider) for r in self.running.values() if not r.killed}
            usable = self.usable_keys()
            # The OpenAI key can still send a small direct request when too little is left for a CLI job.
            least = {"claude": MIN_JOB_BUDGET, "codex": MIN_DIRECT_BUDGET}
            self.cap_reached = bool(usable) and all(p not in busy and self._room(p) < least[p] for p in usable)
        for run in victims:
            self._kill_run(run)
            self.log(f"{run.job.id}: stopped, the {KEY_NAMES[key_slot(run.job.provider)]} spend cap was reached")

    def blocked_reason(self) -> str:
        """Why no new job starts right now, in plain words ('' when jobs may start)."""
        if self.total_cap is None:
            return "No spend cap yet. Type one to start."
        if not self.has_key():
            return "No API key saved."
        if not self.usable_keys():
            return "The key you saved has no spend cap. Set one in Settings."
        if not self.started:
            return "Waiting for you to click Start."
        if all(self.provider_block(p) for p in PROVIDERS):
            return "Replace the refused API key in Settings."
        if self._unrecovered:
            return self.recovery_block()
        if self.paused:
            return "Paused."
        if self.cap_reached:
            return f"The spend cap is reached, or less than ${MIN_JOB_BUDGET:.0f} is left under it. No new jobs start until you raise it or start fresh."
        if self.waiting_room:
            return f"Waiting: less than ${MIN_JOB_BUDGET:.0f} is left under the cap while jobs run. The next job starts if one ends cheaper, or when you raise the cap."
        return ""

    def recovery_block(self) -> str:
        if not self._unrecovered:
            return ""
        return (f"No job starts until Sidecar can read what an earlier job spent ({', '.join(sorted(self._unrecovered))}). "
                "Another program holds its files.")

    # ---- queue
    def _own_folder(self, name: str) -> bool:
        """A link or junction may replace one of a project's folders while the dashboard is open."""
        folder = self.dirs[name]
        try:
            return folder.is_dir() and folder.resolve(strict=True) == folder.absolute()
        except (OSError, RuntimeError):
            return False

    def queue_error(self) -> str:
        if self._own_folder("queue"):
            return ""
        return "Queue unavailable. Restore this project's queue folder without links."

    def queued_files(self) -> list[Path]:
        def mtime(p: Path) -> float:
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0

        if self.queue_error():
            return []
        jobs = (p for p in self.dirs["queue"].glob("*.md") if not p.is_symlink())
        return sorted(jobs, key=lambda p: (mtime(p), p.name))

    def lane_count(self, lane: str) -> int:
        return sum(1 for r in self.running.values() if r.job.lane == lane)

    def safe_tick(self) -> None:
        try:
            self.tick()
        except Exception as e:
            self.log(f"tick failed ({type(e).__name__}: {e}); carrying on")

    def tick(self) -> None:
        self._collect()
        self._cap_check()  # before anything that reads or writes other files, which may fail
        for job_id, (dest, text) in list(self._unwritten.items()):
            try:
                atomic_write(dest, text)
                del self._unwritten[job_id]
            except OSError:
                pass
        if self._unrecovered:
            self._recover_running()
        if self._unsaved:
            try:
                self.save_state()
            except OSError:
                pass
        elif self._ended:
            self._clear_ended()
        self._write_records()
        self.waiting_room = False
        self.worktree_errors.clear()
        if self.usable_keys() and self.started and not (self._unrecovered or self.paused or self.cap_reached):
            for f in self.queued_files():
                try:
                    if not self._consider(f):
                        break
                except Exception as e:
                    self.log(f"{f.stem}: skipped this tick ({type(e).__name__}: {e})")
    def worktree(self, provider: str) -> Path:
        return self.cfg.worktrees.get(provider, self.repo)

    def worktree_block(self, job: Job) -> str:
        if job.expected_worktree and Path(job.expected_worktree) != self.worktree(job.provider):
            return f"This job requires its original checkout at {job.expected_worktree}. Restore the worktree setting."
        return self.worktree_errors.get(job.provider, "")

    def _consider(self, f: Path) -> bool:
        """Start f if it may start. False means: start nothing more this tick."""
        if f.stem in self.running or f.stem in self._ended or (self.dirs["running"] / f.name).exists():
            return True  # same id still running, or its charge is not saved yet: leave this one queued
        if not SESSION_RE.match(f.stem):  # the page could not open, stop or continue it
            self._reject(f, "the file name must be 1 to 120 letters, digits, - or _ before .md")
            return True
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return True  # being written right now; next tick
        try:
            job = parse_job(text, f.stem, self.cfg, self.default_provider)
        except JobError as e:
            self._reject(f, str(e))
            return True
        if self.provider_block(job.provider):
            return True
        if len(self.running) >= self.state["parallel"]:
            return False  # jobs at once reached: nothing more starts this tick
        if self.lane_count(job.lane) >= self.cfg.lanes.get(job.lane, 1):
            return True
        # Re-checked before every start: the key's cap minus what is spent and what the jobs already
        # running have cost so far. One key running out never blocks jobs on the other.
        room = self._room(job.provider)
        slot = key_slot(job.provider)
        busy = self.state["key_caps"][slot] is not None and any(key_slot(r.job.provider) == slot for r in self.running.values())
        if room < _least_room(job.provider) and busy:
            self.waiting_room = True
        if self.budget_wait(job) or room < _least_room(job.provider) or self.worktree_block(job):
            return True
        misfit = self._no_room.get(f.stem)
        if job.provider == "openai" and misfit and misfit[1] >= room and misfit[0] == f.stat().st_mtime_ns:
            return True
        if job.provider in self.cfg.worktrees:
            if any(r.job.provider == job.provider for r in self.running.values()):
                return True  # one writer per explicitly assigned checkout
            try:
                check_worktree(self.repo, self.worktree(job.provider))
            except ConfigError as exc:
                self.worktree_errors[job.provider] = str(exc)
                return True
        # Claude receives the remaining room as a separate CLI safety stop.
        self._start(f, job, room)
        return True

    def _requeue(self, run: Run) -> bool:
        """Put a direct job back in the queue: its request did not fit under the cap and nothing was
        sent. It starts again only with more room or when its file changed."""
        job_id, queued = run.job.id, self.dirs["queue"] / run.path.name
        try:
            if queued.exists() or not all(self._own_folder(name) for name in ("running", "queue")):
                return False
            changed = run.path.stat().st_mtime_ns
            move_job(run.path, self.dirs["queue"])
        except OSError:
            return False  # reported as failed instead
        self._no_room[job_id] = (changed, run.room)
        try:  # none of these holds a cost
            self._sidecar(job_id).unlink(missing_ok=True)
            if run.history:  # its earlier report belongs in the list again, with its own brief
                folder = Path(run.history).stem.rsplit("-", 1)[1]
                if all(self._own_folder(name) for name in ("briefs", "history", folder)):
                    if run.old_brief is None:
                        self._brief_path(job_id).unlink(missing_ok=True)
                    else:
                        atomic_write(self._brief_path(job_id), run.old_brief)
                    os.replace(run.history, self.dirs[folder] / f"{job_id}.md")
        except OSError as e:
            self.log(f"{job_id}: its earlier report stays in .sidecar/history ({type(e).__name__})")
        self.log(f"{job_id}: waiting, its request may cost more than is left under the OpenAI cap")
        return True

    def _misfit_reason(self, job_id: str) -> str:
        if job_id not in self._no_room:
            return ""
        if any(key_slot(r.job.provider) == "codex" for r in self.running.values()):
            return "Waiting for reserved API spend to settle."
        return "This request may cost more than is left under the OpenAI cap. Raise the cap or start fresh in Settings. If you made its files smaller, save the cap again."

    def _reject(self, f: Path, why: str) -> None:
        text = f.read_text(encoding="utf-8", errors="replace")
        reason = _short(self.redact(why), 460)
        # An id the page can open, and never one whose finished report this would replace.
        base = re.sub(r"[^A-Za-z0-9_-]+", "-", f.stem).strip("-")[:100] or "job"
        name = self.redact(quote(f.name))
        job_id, n = base, 1

        def taken() -> bool:
            queued = self.dirs["queue"] / f"{job_id}.md"
            if job_id in self.running or job_id in self._ended or (queued != f and queued.exists()):
                return True
            old = self.job_info(job_id)
            # Only the same file's own rejection may be replaced: "a b.md" and "a.b.md" share an id.
            return bool(old) and (old["meta"].get("result") != "rejected" or old["meta"].get("file") != name)

        while taken():
            n += 1
            job_id = f"{base}-{n}"
        report = f"---\nid: {job_id}\ntitle: {_short(f.stem)}\nfile: {name}\nresult: rejected\nreason: Bad job file: {reason}\ncost_usd: 0\n---\n\n## File\n\n{text}"
        atomic_write(self.dirs["failed"] / f"{job_id}.md", self.redact(report))
        f.unlink()
        self.log(f"{f.stem}: rejected ({why})")

    def _archive_reports(self, job_id: str) -> str:
        """Move this job's earlier reports to history/. Returns the newest one's path, or ''."""
        moved = ""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        for folder in ("failed", "done"):
            old = self.dirs[folder] / f"{job_id}.md"
            if old.exists():
                moved = str(self.dirs["history"] / f"{job_id}-{stamp}-{folder}.md")
                os.replace(old, moved)
        return moved

    def _save_run(self, run_id: str, job: Job, sid: str, brief: str, reserved: float = 0.0) -> None:
        data = {"run_id": run_id, "session_id": sid, "brief": self.redact(brief), "provider": job.provider, "worktree": str(self.worktree(job.provider)),
                "model": job.model, "effort": job.effort, "scope": self.redact(job.scope()), "reserved": reserved}
        atomic_write(self._sidecar(job.id), json.dumps(data) + "\n")

    def _start(self, f: Path, job: Job, room: float) -> None:
        self._no_room.pop(job.id, None)
        side = self._sidecar(job.id)
        brief = job.body
        if job.resume:
            brief = self.original_brief(job.id).strip() or job.body
        # First, and it must succeed: crash recovery counts this run's cost from this line on.
        again = self.report_path(job.id)
        text = (f"{CONTINUED} {job.provider} session. Your message:\n{job.body.strip()}" if job.resume
                else "Started over from the brief." if again else "Job started.")
        log = self.log_path(job.id)
        _end_line(log)  # a crash may have cut the last run's line short
        size = log.stat().st_size if log.exists() else 0
        self.write_log(job.id, {"type": "sidecar", "run_start": True, "text": self.redact(text)})
        old_brief = None
        try:
            if again and job.provider == "openai" and self._brief_path(job.id).exists():
                old_brief = self._brief_path(job.id).read_text(encoding="utf-8")
            history = self._archive_reports(job.id)  # a continuation or retry of a finished job
            if not job.resume:
                atomic_write(self._brief_path(job.id), self.redact(job.body))
            run_id = uuid.uuid4().hex
            self._save_run(run_id, job, job.resume, brief)
            path = move_job(f, self.dirs["running"])
        except OSError:  # nothing started: the next tick tries again, so leave no start in the log
            os.truncate(log, size)
            side.unlink(missing_ok=True)
            raise
        run = Run(job=job, path=path, old_brief=old_brief, cwd=self.worktree(job.provider), started=time.time(), run_id=run_id, room=room, key=self.key_for(job.provider), brief=brief, history=history)
        if job.provider == "openai":
            run.request = responses.Request()
            run.reserved = room  # narrowed by payload() before the network call
        run.live.session_id = job.resume
        run.thread = threading.Thread(target=self._run, args=(run,), daemon=True)
        self.running[job.id] = run
        run.thread.start()
        self.log(f"{job.id}: {'continued' if job.resume else 'started'} ({job.model}/{job.effort}, {job.lane})")

    def _make_job_object(self, proc: subprocess.Popen) -> WinJob | None:
        if os.name != "nt":
            return None
        try:
            return WinJob.for_process(proc)
        except Exception as e:
            self.log(f"no job object ({type(e).__name__}: {e}); if Sidecar dies this job's processes keep running")
            return None

    def _kill_run(self, run: Run) -> None:
        if run.request:
            run.request.cancel()
        if run.jobobj:
            try:
                run.jobobj.terminate()
            except Exception:
                pass
        if run.proc:
            kill_tree(run.proc)

    def _end_job_object(self, run: Run) -> None:
        """Kill whatever the job left running, then drop the job object."""
        jobobj, run.jobobj = run.jobobj, None
        if jobobj:
            try:
                jobobj.terminate()
                jobobj.close()
            except Exception:
                pass
        elif os.name != "nt" and run.proc:
            kill_tree(run.proc)  # its process group may outlive it

    def _remove_raw(self, path: Path) -> None:
        for _ in range(50):  # a killed process can hold the file for a moment
            try:
                path.unlink()
                return
            except FileNotFoundError:
                return
            except OSError:
                time.sleep(0.1)
        try:
            path.write_bytes(b"")
            self.log(f"could not delete {path.name}; emptied it instead")
        except OSError:
            self.log(f"could not delete or empty {path}")

    def _pump(self, run: Run, reader: "LineReader", final: bool = False) -> None:
        """Read the job's new stdout lines: redact each whole line first, then parse and log it.
        The log is written once per read, not once per event."""
        lines: list[str] = []

        def flush() -> None:
            try:
                self._append_log(run.job.id, lines)
            except OSError:
                pass
            lines.clear()

        try:
            for raw_line in reader.read(final):
                self._pump_line(run, raw_line, lines, flush)
        finally:
            if lines:
                flush()

    def _pump_line(self, run: Run, raw_line: bytes, lines: list[str], flush) -> None:
        text = self.redact(raw_line.decode("utf-8", errors="replace").rstrip("\r"))
        if not text.strip():
            return
        try:
            ev = json.loads(text)
            if "\\u" in text:
                # A JSON escape can hide a credential until after decoding.
                ev = json.loads(self.redact(json.dumps(ev, ensure_ascii=False)))
        except ValueError:
            ev = None
        if not isinstance(ev, dict):
            ev = {"type": "raw", "text": text[:MAX_LOG_LINE]}
        if run.job.provider == "codex":
            if ev.get("type") == "thread.started":
                thread = ev.get("thread_id")
                if isinstance(thread, str) and SESSION_RE.fullmatch(thread) and not thread.startswith("-"):
                    run.codex_thread = thread
            same_thread = bool(run.codex_thread) and (not run.job.resume or run.job.resume == run.codex_thread)
            ev = codex.event(ev, run.job.model, run.codex_message, run.previous_usage if same_thread else {})
            if ev is None:
                return
            if ev.get("codex_totals") and not same_thread:
                # Keep reported spend, but never assign another thread's baseline to this one.
                ev.pop("codex_totals")
                ev.update(is_error=True, result="Codex did not confirm the expected session ID.")
            if ev["type"] == "assistant":
                for block in ev["message"]["content"]:
                    if block["type"] == "text":
                        run.codex_message = block["text"]
        if ev.get("type") == "stream_event":
            # --include-partial-messages: keep only the usage of message_start / message_delta,
            # cut down, so the log stays about the size it was. Text and tool deltas are dropped.
            se = ev.get("event") if isinstance(ev.get("event"), dict) else {}
            if se.get("type") == "message_start" and isinstance(se.get("message"), dict):
                m = se["message"]
                small = {"type": "message_start", "message": {"id": m.get("id"), "model": m.get("model"), "usage": m.get("usage")}}
            elif se.get("type") == "message_delta":
                small = {"type": "message_delta", "usage": se.get("usage")}
            else:
                return
            ev = {"type": "stream_event", "event": small, "parent_tool_use_id": ev.get("parent_tool_use_id"), "session_id": ev.get("session_id")}
        sid = ev.get("session_id")
        if not run.live.session_id and isinstance(sid, str) and SESSION_RE.fullmatch(sid) and not sid.startswith("-"):
            # On disk before feed() makes it live, so whoever sees the live id (a stop, the
            # page, a crash restart) finds the same id in the sidecar.
            try:
                self._save_run(run.run_id, run.job, sid, run.brief)
            except OSError:
                pass
        new = run.live.feed(ev, time.time())
        lines.append(self._log_line(ev))
        if run.job.provider == "codex" and "codex_totals" in ev and run.live.session_id:
            flush()  # the log must hold this usage before the baseline for the next turn moves
            path = self.codex_home(run.job.id) / f"usage-{run.live.session_id}.json"
            atomic_write(path, json.dumps(ev["codex_totals"]))
        for s in new:
            self.note(run.job.id, run.job.title, s)

    def codex_home(self, job_id: str) -> Path:
        return self.root.resolve() / "codex" / hashlib.sha256(job_id.encode()).hexdigest()[:16]

    def _run_openai(self, run: Run) -> None:
        job = run.job
        request = run.request
        deadline = time.monotonic() + job.timeout_min * 60
        timer = threading.Timer(job.timeout_min * 60, request.cancel)
        timer.daemon = True
        timer.start()
        result = {"type": "result", "is_error": True, "result": "OpenAI request failed."}

        def check():
            if time.monotonic() >= deadline:
                raise TimeoutError
            if run.killed or request.cancelled.is_set():
                raise responses.Failure("Request stopped.")

        try:
            check()
            files = responses.read_files(run, self.cfg.locked_paths, self.redact)
            responses.check_drive(run, self.dirs["tmp"])
            rules = JOB_RULES + "\n" + self.cfg.rules
            body, bound = responses.payload(job, files, rules, PRICES[job.model], run.room, self.redact)
            run.reserved = bound
            self._save_run(run.run_id, job, "", run.brief, bound)
            self.note(job.id, job.title, f"OpenAI API request with {len(files)} scoped files")
            check()
            run.launched = True
            data = request.send(body, run.key, deadline - time.monotonic())
            request.pending_usage = True
            result["modelUsage"] = responses.usage(data, job.model)
            request.pending_usage = False
            run.live.feed(dict(result), time.time())
            # Persist only measured usage, never the request, answer payload or file snapshots.
            self.write_log(job.id, {"type": "result", "modelUsage": result["modelUsage"]})
            check()
            answer = responses.unpack(data)
            report = self.redact(answer["report"])
            if responses.SECRET.search(report):
                raise responses.Failure("The response appears to contain credentials. Output withheld.")
            if run.live.job_cost()[0] > bound + 1e-6:
                raise responses.Failure("Reported usage exceeded the reserved amount. Edits withheld.")
            if answer["complete"] and not NOT_DONE_RE.match(report):
                changes = responses.checked_edits(files, job.outputs, answer["edits"], self.redact)
                responses.apply(changes, files, run, self.cfg.locked_paths, self.dirs["tmp"], self.redact, check)
                if changes:
                    report += "\n\nSidecar applied " + ", ".join(changes) + "."
                    for path in changes:
                        self.write_log(job.id, {"type": "assistant", "message": {"content": [
                            {"type": "tool_use", "name": "Edit", "input": {"file_path": self.redact(path)}}]}})
            elif not NOT_DONE_RE.match(report):
                report = "Not done: " + report
            result.update(result=report, is_error=False)
        except responses.Failure as exc:
            run.no_room = isinstance(exc, responses.NoRoom)
            result["result"] = str(exc)
        except TimeoutError:
            run.outcome = "timeout"
            result["result"] = "OpenAI request timed out."
        except (OSError, UnicodeError):
            result["result"] = "Check file paths, UTF-8 encoding, network access and any partially applied edits."
        except Exception:
            result["result"] = "Could not process the OpenAI response. Check the request scope and try again."
        finally:
            timer.cancel()
            if run.killed:
                run.outcome = "killed"
            elif time.monotonic() >= deadline:
                run.outcome = "timeout"
            elif not run.outcome:
                run.outcome = "exit"
            run.returncode = int(result["is_error"])
            run.live.feed(result, time.time())
            self.write_log(job.id, result)

    def _output_prints(self, run: Run) -> dict:
        """The job's declared outputs. A link out of the checkout or into .sidecar/ is never opened."""
        prints, base = {}, run.cwd.resolve()
        for name in run.job.outputs:
            p = run.cwd / name
            try:
                real = p.resolve()
                ours = real.is_relative_to(base) and not real.is_relative_to(self.root.resolve())
                ours = ours and STATE_DIR_NAME not in (part.lower() for part in real.parts)  # another checkout's
            except (OSError, RuntimeError):  # a loop of links
                ours = False
            prints[name] = _fingerprint(p) if ours else _fingerprint(p, contents=False)
        return prints

    def _run(self, run: Run) -> None:
        if run.job.provider == "openai":
            self._run_openai(run)
            return
        tmp = self.dirs["tmp"]
        raw = {n: tmp / f"{run.job.id}.{n}" for n in ("in", "out", "err")}
        reader: LineReader | None = None
        try:
            job = run.job
            executable = self.codex_cmd if job.provider == "codex" else self.claude_cmd
            if not executable:
                run.outcome, run.stderr = "error", f"Could not find {job.provider} on PATH. Install the CLI and restart Sidecar."
                return
            home = None
            if job.provider == "codex":
                home = self.codex_home(job.id)
                if job.resume:
                    usage = home / f"usage-{job.resume}.json"
                    if usage.exists():
                        run.previous_usage = json.loads(usage.read_text(encoding="utf-8"))
                external = str(self.root.resolve()) if run.cwd != self.repo else ""
                atomic_write(home / "config.toml", codex.config(self.cfg.locked_paths, external))
                cmd = codex.command(executable, job.model, job.effort, job.resume)
            else:
                cmd = build_command(executable, job, run.room, self.permission_mode,
                                    settings_path=self.job_settings, cfg=self.cfg)
            env = child_env(run.key, job.provider, home)
            raw["in"].write_bytes((job.body + job_rules(self.cfg, job.provider)).encode("utf-8"))
            extra = {} if os.name == "nt" else {"start_new_session": True}
            # Here, not in the scheduler: a large output takes a while to read.
            run.outputs_before = self._output_prints(run)
            if run.killed:  # stopped while preparing: nothing was launched or spent
                run.outcome = "killed"
                return
            with raw["in"].open("rb") as fin, raw["out"].open("wb") as fout, raw["err"].open("wb") as ferr:
                try:
                    proc = subprocess.Popen(cmd, stdin=fin, stdout=fout, stderr=ferr, cwd=run.cwd, env=env, **extra)
                except OSError as e:
                    run.outcome, run.stderr = "error", f"could not start {job.provider}: {type(e).__name__}: {e.strerror or ''}"
                    return
            run.launched = True
            run.jobobj = self._make_job_object(proc)
            run.proc = proc
            if run.killed:  # stopped before the child existed
                self._kill_run(run)
            reader = LineReader(raw["out"], self._keys)
            deadline = time.monotonic() + run.job.timeout_min * 60
            while True:
                try:
                    proc.wait(timeout=0.25)
                    run.outcome = "killed" if run.killed else "exit"
                    break
                except subprocess.TimeoutExpired:
                    self._pump(run, reader)
                    if time.monotonic() < deadline:
                        continue
                    self._kill_run(run)
                    run.outcome = "killed" if run.killed else "timeout"
                    try:
                        proc.wait(timeout=KILL_WAIT_S)
                    except subprocess.TimeoutExpired:
                        self.log(f"{run.job.id}: still alive {KILL_WAIT_S}s after kill")
                    break
            run.returncode = proc.returncode
        except Exception as e:
            run.outcome = "error"
            run.stderr = f"sidecar error: {type(e).__name__}: {e}"
            if run.proc:
                self._kill_run(run)
        finally:
            self._end_job_object(run)
            try:
                if run.launched:
                    self._pump(run, reader or LineReader(raw["out"], self._keys), final=True)
            except Exception as e:
                self.log(f"{run.job.id}: could not read the last events ({type(e).__name__})")
            if run.outcome == "exit" and run.returncode == 0:
                run.outputs_after = self._output_prints(run)
            try:
                run.stdout = self.redact(read_tail(raw["out"]))
                run.stderr = self.redact(read_tail(raw["err"])) + (("\n" + run.stderr) if run.stderr else "")
            except Exception as e:
                run.stderr = self.redact(f"{run.stderr}\ncould not read output: {type(e).__name__}: {e}")
            for p in raw.values():
                self._remove_raw(p)

    def _collect(self) -> None:
        for job_id, run in list(self.running.items()):
            if run.thread and not run.thread.is_alive():
                del self.running[job_id]
                if run.no_room and not run.killed and self._requeue(run):
                    continue
                if run.request and run.request.pending_usage:
                    self.state["unconfirmed"] += run.reserved
                try:
                    self._finish(run)
                except Exception as e:
                    self.log(f"{job_id}: report failed ({type(e).__name__}: {e})")
                    try:
                        self._finish_fallback(run)
                    except Exception as e2:
                        self.log(f"{job_id}: fallback failed too ({type(e2).__name__}: {e2})")

    def _is_auth_error(self, run: Run, data: dict | None, text: str) -> bool:
        if run.live.job_cost()[0] > 0:
            return False
        if run.job.provider == "codex" and re.search(r"\b401 Unauthorized\b", run.stderr + "\n" + text, re.I):
            return True
        if data and _finite_number(data.get("total_cost_usd")) and data["total_cost_usd"] > 0:
            return False  # it spent, so the key worked
        return bool(run.live.auth_error or AUTH_ERROR_RE.search(run.stderr) or AUTH_ERROR_RE.search(text))

    def _finish(self, run: Run) -> None:
        job, key = run.job, run.key
        data = run.live.result or (parse_result(run.stdout) if job.provider == "claude" else None)
        if data is not None and data.get("type", "result") != "result":
            data = None  # stream-json without a result event: no report, no cost
        duration = time.time() - run.started
        passed = run.outcome == "exit" and run.returncode == 0 and bool(data) and not data.get("is_error")
        text = (data or {}).get("result") or ""
        if not isinstance(text, str):
            text = json.dumps(text)
        if not text and not data:
            text = "\n".join(run.live.texts[-1:]) or self.redact(redact(run.stdout, key))[-4000:]
        auth = not passed and run.launched and self._is_auth_error(run, data, text)
        sid = run.live.session_id or str((data or {}).get("session_id") or "") or job.resume
        sid = sid if SESSION_RE.match(sid or "") else ""
        # Measured only: the tokens the stream showed x prices.json. The program's own
        # total_cost_usd is never charged (it can be an estimate). A model with no listed price
        # counts at the worst-case price so the cap still holds.
        if auth or not run.launched:
            cost, priced = 0.0, True  # key refused, or the program never started
        else:
            cost, priced = run.live.job_cost()
        cost_note = "counted from tokens" if priced else "counted from tokens; a model had no listed price, so the worst-case price was used"
        if job.provider in ("codex", "openai") and run.launched and not auth and not (data or {}).get("modelUsage"):
            cost_note = ("Codex" if job.provider == "codex" else "OpenAI") + " did not report usage. This turn may have incurred uncounted charges"
        not_done = ""
        if passed:
            if run.live.refused_edits:
                not_done = f"file changes were refused ({', '.join(sorted(set(run.live.refused_edits)))})"
            else:
                after = {p: run.outputs_after.get(p, UNREADABLE) for p in run.outputs_before}
                unknown = [p for p, before in run.outputs_before.items() if UNREADABLE in (before, after[p])]
                unchanged = [p for p, before in run.outputs_before.items() if _same_print(before, after[p])]
                if unknown:
                    not_done = "these files it was to change could not be read to check them: " + ", ".join(unknown)
                elif unchanged:
                    not_done = "these files it was to change are unchanged: " + ", ".join(unchanged)
                elif NOT_DONE_RE.match(text):
                    not_done = "the runner reported incomplete work"
        if auth:
            result = "auth_error"
        elif passed and not_done:
            result = "not_done"
        elif passed:
            result = "pass"
        elif run.stopped_by_user:
            result = "stopped"
        elif run.stopped_for_cap:
            result = "cap_lowered"
        else:
            result = run.outcome if run.outcome in ("timeout", "killed", "error") else "fail"
        subtype = str((data or {}).get("subtype") or "")
        reason = RESULT_WORDS.get(result, result)
        if result == "cap_lowered":
            reason = f"Stopped: the {KEY_NAMES[key_slot(job.provider)]} spend cap was reached"
        if result == "fail" and job.provider == "codex" and codex.CREDIT_RESTRICTION in text:
            reason = codex.CREDIT_GUIDANCE
        elif result == "fail" and subtype in SUBTYPE_WORDS:
            reason += f": {SUBTYPE_WORDS[subtype]}"
        elif result == "timeout":
            reason += f" ({job.timeout_min:g} min)"
        elif result == "not_done":
            reason += f": {not_done}"
        passed = result == "pass"
        tokens = run.live.tokens()
        lines = [
            "---",
            f"id: {job.id}",
            f"title: {job.title}",
            f"provider: {job.provider}",
            f"worktree: {run.cwd}",
            f"model: {job.model}",
            f"effort: {job.effort}",
            f"lane: {job.lane}",
            job.scope().rstrip("\n"),
            f"result: {result}",
            f"reason: {reason}",
            f"cost_usd: {cost:.4f}" + (f" ({cost_note})" if cost_note else ""),
            f"duration_s: {duration:.1f}",
            f"exit_code: {run.returncode}",
            f"subtype: {subtype}",
            f"session_id: {sid}",
            f"continued: {'yes' if job.resume else 'no'}",
            f"tokens_in: {tokens['in']}",
            f"tokens_out: {tokens['out']}",
            f"log: {self.log_path(job.id)}",
            f"finished: {datetime.now().isoformat(timespec='seconds')}",
            "---",
            "",
            "## Report",
            "",
            text.strip() or "(no report text)",
            "",
        ]
        if not passed and run.stderr.strip():
            lines += ["## Stderr (last 40 lines)", "", "\n".join(run.stderr.strip().splitlines()[-40:]), ""]
        if job.resume:
            lines += ["## Your message", "", job.body.strip(), ""]
        lines += ["## Brief", "", (run.brief or job.body).strip(), ""]
        self._write_report(job.id, "done" if passed else "failed", self.redact(redact("\n".join(lines), key)))
        run.charged = True
        self._charge(run.run_id, job.id, job.title, job.provider, job.model, result, duration, run.live, cost, priced, cost_note)
        try:
            self.write_log(job.id, {"type": "sidecar", "text": f"{reason}. Charged ${cost:.4f}" + (f" ({cost_note})" if cost_note else "") + "."})
        except OSError:
            pass
        self.note(job.id, job.title, f"{reason}. Charged ${cost:.2f}" + (f" ({cost_note})" if cost_note else ""))
        self.log(f"{job.id}: {result}, ${cost:.2f}, {duration:.0f}s")
        if auth and run.key == self.key_for(job.provider):
            self.refused.add(key_slot(job.provider))
            self.log(f"{job.id}: {self.provider_block(job.provider)}")

    def _write_report(self, job_id: str, folder: str, text: str) -> None:
        """Never raises: a full disk must not hide what the job spent. The next ticks try again."""
        dest = self.dirs[folder] / f"{job_id}.md"
        try:
            atomic_write(dest, text)
        except OSError as e:
            self._unwritten[job_id] = (dest, text)
            self.log(f"{job_id}: could not write its report ({type(e).__name__}); trying again every second")

    def _finish_fallback(self, run: Run) -> None:
        """_finish crashed: charge what it spent and move the job out of running/."""
        if run.charged:
            return  # the report and the charge are in; only a note about them failed
        job = run.job
        cost, how = self.run_cost(run)
        note = "counted from tokens" if how == "counted" else "counted from tokens at the worst-case price"
        sid = run.live.session_id if SESSION_RE.match(run.live.session_id or "") else ""
        report = (
            f"---\nid: {job.id}\ntitle: {job.title}\nprovider: {job.provider}\nworktree: {run.cwd}\nmodel: {job.model}\neffort: {job.effort}\nlane: {job.lane}\n"
            f"{job.scope()}result: error\nreason: {RESULT_WORDS['error']}\n"
            f"cost_usd: {cost:.4f} ({note}, Sidecar failed writing the report)\nsession_id: {sid}\n"
            f"finished: {datetime.now().isoformat(timespec='seconds')}\n---\n\n"
            "## Report\n\nSidecar failed while writing this job's report (see .sidecar/sidecar.log).\n\n## Output (tail)\n\n"
            + run.stdout[-4000:]
            + "\n\n## Brief\n\n"
            + (run.brief or job.body)
        )
        self._write_report(job.id, "failed", self.redact(report))
        run.charged = True
        self._charge(run.run_id, job.id, job.title, job.provider, job.model, "error", time.time() - run.started,
                     run.live, cost, how == "counted", note)

    # ---- quit
    def kill_all(self) -> None:
        for run in list(self.running.values()):
            run.killed = True
            self._kill_run(run)
        for run in list(self.running.values()):
            if run.thread:
                run.thread.join(timeout=KILL_WAIT_S)
        self._collect()

    # ---- one job: stop, retry, continue
    def stop_job(self, job_id: str) -> bool:
        """Kill one running job. It is labelled 'stopped by you'."""
        run = self.running.get(job_id)
        if not run:
            return False
        run.stopped_by_user = True
        run.killed = True
        self._kill_run(run)
        self.log(f"{job_id}: stopped by you")
        return True

    def _brief_path(self, job_id: str) -> Path:
        return self.dirs["briefs"] / f"{job_id}.md"

    def original_brief(self, job_id: str, info: dict | None = None) -> str:
        """The job's first brief: kept in briefs/ at start; old reports fall back to their Brief section."""
        try:
            return self._brief_path(job_id).read_text(encoding="utf-8")
        except OSError:
            info = info or self.job_info(job_id)
            return (info or {}).get("sections", {}).get("Brief", "")

    def report_path(self, job_id: str) -> Path | None:
        if not SESSION_RE.match(job_id or ""):
            return None
        for d in ("done", "failed"):
            p = self.dirs[d] / f"{job_id}.md"
            if p.exists():
                return p
        return None

    def job_info(self, job_id: str) -> dict | None:
        """Front matter and sections of a finished job's report."""
        p = self.report_path(job_id)
        if not p:
            return None
        meta, sections = split_report(p.read_text(encoding="utf-8", errors="replace"))
        meta["folder"] = p.parent.name
        return {"meta": meta, "sections": sections, "path": p}

    def _queue_text(self, job_id: str, meta: dict, body: str, resume: str = "") -> Path:
        if error := self.queue_error():
            raise ValueError(error)
        dest = self.dirs["queue"] / f"{job_id}.md"
        if dest.exists() or job_id in self.running:
            raise ValueError("that job is already queued or running")
        lines = ["---", f"provider: {meta['provider']}", f"model: {meta['model']}", f"effort: {meta['effort']}", f"lane: {meta['lane']}", f"title: {meta['title']}"]
        original = Path(meta.get("worktree") or self.repo)
        if original != self.worktree(meta["provider"]):
            raise ValueError(f"This job used {original}. Restore its checkout or start a new job.")
        lines.append(f"expected_worktree: {original}")
        if resume:
            lines.append(f"resume: {resume}")
        if meta.get("inputs"):
            lines.append(f"inputs: {meta['inputs']}")
        if meta.get("outputs"):  # a follow-up may change other files, so its own are not checked
            lines.append(f"{'retry_outputs' if resume else 'outputs'}: {meta['outputs']}")
        if meta.get("timeout_min"):
            lines.append(f"timeout_min: {meta['timeout_min']}")
        lines += ["---", body.rstrip() + "\n"]
        atomic_write(dest, self.redact("\n".join(lines)))
        return dest

    def _job_meta(self, info: dict) -> dict:
        m = info["meta"]
        meta = {"model": m.get("model", ""), "effort": m.get("effort", ""), "lane": m.get("lane", ""), "title": m.get("title", "")}
        meta["worktree"] = m.get("worktree")
        meta["timeout_min"] = m.get("timeout_min")
        meta["outputs"] = m.get("retry_outputs") or m.get("outputs")
        meta["inputs"] = m.get("inputs")
        provider = meta["provider"] = m.get("provider", "claude")
        if (provider not in RUNNERS or meta["model"] not in PROVIDER_MODELS[provider]
                or meta["effort"] not in PROVIDER_EFFORTS[provider] or meta["lane"] not in self.cfg.lanes or not meta["title"]):
            raise ValueError("this job's report has no model, effort, lane or title, so it cannot be run again")
        return meta

    def retry(self, job_id: str) -> None:
        """Queue the job's brief again. It starts over (a fresh session)."""
        info = self.job_info(job_id)
        if not info:
            raise ValueError("no finished job with that id")
        brief = self.original_brief(job_id, info).strip()
        if not brief:
            raise ValueError("this job's report has no brief")
        self._queue_text(job_id, self._job_meta(info), brief)
        self.note(job_id, info["meta"].get("title", ""), "Queued again from the start (Retry).")

    def continue_job(self, job_id: str, message: str = "") -> None:
        """Queue a turn in the same provider session. Same cap, lanes and rules."""
        info = self.job_info(job_id)
        if not info:
            raise ValueError("no finished job with that id")
        sid = info["meta"].get("session_id", "")
        if not SESSION_RE.fullmatch(sid or "") or sid.startswith("-"):
            raise ValueError("this job has no session id, so it cannot be continued; Retry starts it over")
        message = (message or "").strip() or "Carry on with the job from where you stopped. Finish it, then give your report."
        if len(message) > 20000:
            raise ValueError("the message is too long (20,000 characters at most)")
        self._queue_text(job_id, self._job_meta(info), message, resume=sid)
        self.note(job_id, info["meta"].get("title", ""), "Will carry on in the same conversation: " + _short(message, 120))

    # ---- reading for the page
    def run_mark(self, job_id: str) -> tuple:
        """Changes when the job starts, ends or is replaced. Call under the app lock."""
        run, report = self.running.get(job_id), self.report_path(job_id)
        return run.run_id if run else "", report, report.stat().st_mtime_ns if report else 0

    def handover(self, job_id: str) -> str:
        """Plain text another session can pick up from."""
        run = self.running.get(job_id)
        info = self.job_info(job_id)
        if not run and not info:
            raise ValueError("no job with that id")
        live = replay_log(self.log_path(job_id), session=True)
        if run:
            title, brief, sid = run.job.title, run.brief or run.job.body, run.live.session_id
            where = "Still running. Latest step: " + (run.live.steps[-1][1] if run.live.steps else "starting")
        else:
            m = info["meta"]
            title, brief, sid = m.get("title", job_id), self.original_brief(job_id, info), m.get("session_id", "")
            where = (m.get("reason") or RESULT_WORDS.get(m.get("result", ""), m.get("result", ""))) + (
                ". Last step: " + live.steps[-1][1] if live.steps else ""
            )
        out = [f"Hand-over: {title} (Sidecar job {job_id})", "", "## Brief", "", brief.strip() or "(none)", "", "## Where it stopped", "", where, ""]
        if not run and info["sections"].get("Report"):
            out += ["## Its report", "", info["sections"]["Report"], ""]
        out += ["## Its last messages", ""] + ([f"- {_short(t, 600)}" for t in live.texts[-3:]] or ["(none)"]) + [""]
        out += ["## Files it touched (from its Edit and Write calls)", ""] + ([f"- {p}" for p in live.files] or ["(none recorded)"])
        out += ["", "Files changed by shell commands are not in this list.", ""]
        provider = run.job.provider if run else info["meta"].get("provider", "claude")
        cwd = run.cwd if run else info["meta"].get("worktree", self.repo)
        out += ["## Session", "", f"Working folder: {cwd}", f"{provider.capitalize()} session id: {sid or '(none: Retry starts over)'}"]
        if sid and provider == "codex":
            out.append(f"Continue in Sidecar with job ID {job_id}, provider: codex and resume: {sid}.")
        elif sid:
            out.append(f"Continue it with: claude --resume {sid}")
        out += [f"Full log: {self.log_path(job_id)}", ""]
        return self.redact("\n".join(out))

    def _report_files(self, skip=()) -> list[tuple[int, int, str, bool]]:
        """(mtime, size, path, finished well) of every report, newest first."""
        found = []
        for folder in ("done", "failed"):
            with os.scandir(self.dirs[folder]) as entries:
                for e in entries:
                    if not e.name.endswith(".md") or e.name[:-3] in skip:
                        continue
                    try:
                        st = e.stat()
                    except OSError:
                        continue
                    found.append((st.st_mtime_ns, st.st_size, e.path, folder == "done"))
        return sorted(found, reverse=True)

    def jobs(self, files: list | None = None, limit: int = 80) -> list[dict]:
        """Finished and failed jobs, newest first, from their reports' front matter. The page asks
        every 1.5 seconds, so a report is read again only when its file changed."""
        seen: dict[str, tuple] = {}
        out = []
        for mtime, size, path, ok in (self._report_files() if files is None else files)[:limit]:
            known = self._reports.get(path)
            if not known or known[0] != (mtime, size):
                try:
                    with open(path, encoding="utf-8", errors="replace") as f:
                        meta = split_report(f.read(4096))[0]
                except OSError:
                    continue
                result = meta.get("result", "")
                known = (mtime, size), {
                    "id": Path(path).stem,
                    "title": meta.get("title", Path(path).stem),
                    "provider": meta.get("provider", "claude"),
                    "model": meta.get("model", ""),
                    "result": result,
                    "reason": meta.get("reason") or RESULT_WORDS.get(result, result),
                    "cost": meta.get("cost_usd", ""),
                    "session_id": meta.get("session_id", ""),
                    "finished": meta.get("finished", ""),
                    "ok": ok,
                }
            seen[path] = known
            out.append({**known[1], "title": self.redact(known[1]["title"])})
        self._reports = seen
        return out

    def usage(self) -> dict:
        rows = read_ledger(self.ledger)
        since = self.state["count_since"]
        by_model: dict[str, float] = {}
        by_day: dict[str, float] = {}
        for r in rows:
            try:
                c = float(r["cost_usd"])
            except (KeyError, TypeError, ValueError):
                continue
            if not (math.isfinite(c) and c >= 0):
                continue
            if since and str(r.get("time", "")) < since:
                continue  # the page's figures all count from the same moment as the main figure
            by_day[str(r.get("time", ""))[:10]] = by_day.get(str(r.get("time", ""))[:10], 0.0) + c
            by_model[r.get("model") or "?"] = by_model.get(r.get("model") or "?", 0.0) + c
        per_job: dict[str, dict] = {}
        tokens = dict.fromkeys(TOKEN_KEYS, 0)
        seconds, runs = 0.0, 0
        try:
            lines = self.usage_file.read_text(encoding="utf-8", errors="replace").splitlines() if self.usage_file.exists() else []
        except OSError:
            lines = []
        for line in lines:
            try:
                u = json.loads(line)
            except ValueError:
                continue
            if not isinstance(u, dict) or (since and str(u.get("time", "")) < since):
                continue
            j = per_job.setdefault(str(u.get("id")), {"id": u.get("id"), "title": u.get("title"), "model": u.get("model"), "cost": 0.0, "tokens": 0, "in": 0, "out": 0, "seconds": 0.0, "worst_case": False, "runs": 0})
            c = u.get("cost") or 0
            j["cost"] += float(c) if _finite_number(c) else 0.0
            j["runs"] += 1
            j["worst_case"] = j["worst_case"] or u.get("priced") is False
            d = u.get("duration_s") or 0
            if _finite_number(d) and d > 0:
                j["seconds"] += float(d)
                seconds += float(d)
            runs += 1
            for k in tokens:
                v = (u.get("tokens") or {}).get(k, 0)
                if _finite_number(v):
                    tokens[k] += int(v)
                    j["tokens"] += int(v)
                    j["out" if k == "output" else "in"] += int(v)
        days = sorted(by_day.items())[-21:]
        return {
            "since": since,
            "by_model": sorted(({"model": k, "cost": round(v, 4)} for k, v in by_model.items()), key=lambda x: -x["cost"]),
            "by_day": [{"day": d, "cost": round(c, 4)} for d, c in days],
            "per_job": sorted(per_job.values(), key=lambda x: -x["cost"])[:40],
            "tokens": tokens,
            "seconds": round(seconds, 1),
            "runs": runs,
            "counted": round(sum(by_model.values()), 4),
        }

    def status_word(self) -> str:
        if self.refused and all(self.provider_block(p) for p in PROVIDERS):
            return "bad key"
        if not self.usable_keys():
            return "needs setup"
        if not self.started:
            return "ready"
        if self.cap_reached:
            return "cap reached"
        if self.waiting_room or self._unrecovered:
            return "waiting for room"
        if self.paused:
            return "paused"
        return "running"

    def page_state(self) -> dict:
        """Everything the page shows. Never holds the key."""
        now = time.time()
        workers = []
        live_total = 0.0
        key_live = dict.fromkeys(PROVIDERS, 0.0)
        for r in list(self.running.values()):
            live = r.live
            cost, how = self.run_cost(r)
            if not r.charged:
                live_total += cost
                key_live[key_slot(r.job.provider)] += cost
            workers.append(
                {
                    "id": r.job.id,
                    "title": self.redact(r.job.title),
                    "provider": r.job.provider,
                    "worktree": str(r.cwd),
                    "model": live.model or r.job.model,
                    "effort": r.job.effort,
                    "lane": r.job.lane,
                    "seconds": round(now - r.started),
                    # Live cost so far: "counted" (tokens x list price, a running count) or
                    # "worst_case" (a model with no listed price, counted at the worst-case price).
                    "cost": round(cost, 4),
                    "cost_source": how,
                    "tokens": live.tokens(),
                    "steps": [{"t": t, "text": self.redact(s)} for t, s in live.steps[-8:]],
                    "session_id": live.session_id,
                    "continued": bool(r.job.resume),
                    "stopping": r.killed,
                }
            )
        providers = {}
        for p in PROVIDERS:
            limit = self.state["key_caps"][p]
            used = round(self.state["key_spent"][p] + key_live[p], 6)
            left = round(limit - used, 6) if limit is not None else None
            providers[p] = {"saved": bool(self.key_for(p)), "refused": p in self.refused,
                            "reserved": round(self.reserved(p), 6),
                            "cap": limit, "used": used, "remaining": left,
                            "limited": left is not None and left < 0.01}
        queued = []
        for f in self.queued_files():
            try:
                j = parse_job(f.read_text(encoding="utf-8", errors="replace"), f.stem, self.cfg, self.default_provider)
                queued.append({"id": f.stem, "title": self.redact(j.title), "provider": j.provider,
                               "budget_wait": self.budget_wait(j) or self._misfit_reason(f.stem),
                               "key_limited": providers[key_slot(j.provider)]["limited"],
                               "blocked": self.provider_block(j.provider), "worktree": str(self.worktree(j.provider)),
                               "worktree_block": self.redact(self.worktree_block(j)), "model": j.model,
                               "lane": j.lane, "continue": bool(j.resume)})
            except (JobError, OSError):
                queued.append({"id": f.stem, "title": self.redact(f.stem), "model": "?", "lane": "?", "continue": False})
        active = set(self.running) | {j["id"] for j in queued}
        reports = self._report_files(active)
        jobs = self.jobs(reports)
        done = sum(1 for r in reports if r[3])
        return {
            "status": self.status_word(),
            "blocked": self.blocked_reason(),
            "key_saved": self.has_key(),
            "usable": bool(self.usable_keys()),
            "default_provider": self.default_provider,
            "worktrees": {p: str(folder) for p, folder in self.cfg.worktrees.items()},
            "providers": providers,
            "cap": self.total_cap,
            "parallel": self.state["parallel"],
            "spent": round(self.spent, 6),
            "live": round(live_total, 6),
            "headroom": round(sum(max(0.0, (p["remaining"] or 0.0) - p["reserved"]) for p in providers.values()), 6),
            "reserved": round(self.reserved(), 6),
            "unconfirmed": round(self.state["unconfirmed"], 6),
            "count_since": self.state["count_since"],
            # Records not in the totals yet: the page fetches them again when this changes.
            "owed": sum(bool(p.get("row")) + bool(p.get("usage")) for p in self.state["pending"]),
            "started": self.started,
            "paused": self.paused,
            "cap_reached": self.cap_reached,
            "workers": workers,
            "queued": queued,
            "jobs": jobs,
            "counts": {"queued": len(queued), "running": len(workers), "done": done, "failed": len(reports) - done},
            "activity": [dict(a) for a in list(self.activity)[-150:]][::-1],
            "message": self.redact(self.message),
            "alert": " ".join(filter(None, [*(self.provider_block(p) for p in sorted(self.refused)), self.recovery_block()])),
            "root": str(self.root),
        }


# ---------------------------------------------------------------- key vault


class KeyVault:
    """The API key in the system keyring (Windows Credential Manager, macOS Keychain, Secret
    Service on Linux) through the `keyring` package. The key never goes into a file or a log.

    `backend` is for tests only: an object with get_password / set_password / delete_password
    (an in-memory fake), so a test never reads, writes or deletes the real entry."""

    def __init__(self, service: str = KEYRING_SERVICE, user: str = KEYRING_USER, backend=None):
        self.service = service
        self.user = user
        self._backend = backend

    def for_provider(self, provider: str) -> KeyVault:
        if provider == "claude":
            return self
        if provider not in ("codex", "openai"):
            raise ValueError("provider must be claude, codex or openai")
        return KeyVault(self.service, "openai_api_key", self._backend)

    def _kr(self):
        if self._backend is not None:
            return self._backend
        try:
            import keyring  # type: ignore
        except ImportError as e:
            raise KeyVaultError("the `keyring` package is missing: run `pip install keyring`") from e
        return keyring

    def get(self) -> str | None:
        try:
            return self._kr().get_password(self.service, self.user) or None
        except KeyVaultError:
            raise
        except Exception as e:
            raise KeyVaultError(f"could not read the key from the system keyring ({type(e).__name__})") from None

    def set(self, key: str) -> None:
        try:
            self._kr().set_password(self.service, self.user, key)
        except KeyVaultError:
            raise
        except Exception as e:
            raise KeyVaultError(f"could not save the key in the system keyring ({type(e).__name__})") from None

    def delete(self) -> bool:
        kr = self._kr()
        try:
            if not kr.get_password(self.service, self.user):
                return False
            kr.delete_password(self.service, self.user)
            return True
        except Exception as e:
            raise KeyVaultError(f"could not delete the key from the system keyring ({type(e).__name__})") from None


# ---------------------------------------------------------------- command line


def _split_cmd(s: str) -> list[str]:
    if os.name == "nt":
        return [t.strip('"') for t in shlex.split(s, posix=False)]
    return shlex.split(s)


def default_cli(name: str) -> list[str]:
    """Resolve the installed CLI without implicitly searching the project on Windows."""
    suffixes = (".exe", ".cmd", ".bat", ".com") if os.name == "nt" else ("",)
    for entry in os.get_exec_path():
        folder = Path(entry.strip('"') if os.name == "nt" else entry)
        if not folder.is_absolute():
            continue
        for suffix in suffixes:
            candidate = folder / (name + suffix)
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return [str(candidate)]
    return []  # Do not fall back to a bare name at launch.


def dry_run(claude_cmd: list[str] | None) -> int:
    """Run 3 sample jobs on the fake program in a temp folder, print the result, exit."""
    cmd = claude_cmd or [sys.executable, str(HERE / "fake_claude.py")]
    with tempfile.TemporaryDirectory(prefix="sidecar-dry-") as tmp:
        project = Path(tmp)
        w = Sidecar(root=project / STATE_DIR_NAME, repo=project, claude_cmd=cmd, api_key="sk-ant-dry-run-not-a-key", caps={"claude": 50}, cfg=Config())
        samples = [
            ("dry-1", "Sample job", "FAKE cost=0.12 sleep=1\nSample brief."),
            ("dry-2", "Second sample job", "FAKE cost=0.30 sleep=1\nSample brief."),
            ("dry-3", "Sample failing job", "FAKE cost=0.05 fail=1\nSample brief."),
        ]
        for jid, title, body in samples:
            atomic_write(w.dirs["queue"] / f"{jid}.md", f"---\nmodel: sonnet\neffort: low\ntitle: {title}\n---\n{body}\n")
        w.safe_tick()
        end = time.time() + 30
        while (w.running or w.queued_files()) and time.time() < end:
            time.sleep(0.2)
            w.safe_tick()
        s = w.page_state()
        print(f"Spent ${s['spent']:.4f} of cap ${s['cap']:.2f}")
        for j in s["jobs"]:
            m = re.match(r"\s*([0-9.]+)", str(j.get("cost") or "0"))
            print(f"  {j.get('result', ''):<11} ${float(m.group(1)) if m else 0.0:7.4f}  {j.get('title', '')}")
        w.kill_all()
    return 0


def _project_arg(s: str) -> Path:
    p = Path(s).expanduser().resolve()
    if not p.is_dir():
        raise argparse.ArgumentTypeError(f"{s} is not a folder")
    return p


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="sidecar",
        description="Run Claude Code, Codex CLI or OpenAI API jobs with project and optional key spend caps. "
        "Opens a page on 127.0.0.1.",
    )
    ap.add_argument("--project", type=_project_arg, default=None, help="select this project now (default: choose on the page)")
    ap.add_argument("--forget-key", nargs="?", const="claude", choices=PROVIDERS, help="delete one saved API key (default Claude) and exit")
    ap.add_argument("--codex-cmd", help="command used in place of codex")
    ap.add_argument("--dry-run", action="store_true", help="run 3 sample jobs on a fake program in a temp folder, print the result, exit")
    ap.add_argument("--claude-cmd", help="command used in place of `claude` (tests and --dry-run use a stub)")
    ap.add_argument("--permission-mode", default=DEFAULT_PERMISSION_MODE, help=f"claude --permission-mode for jobs (default {DEFAULT_PERMISSION_MODE})")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"page port on 127.0.0.1 (default {DEFAULT_PORT})")
    ap.add_argument("--no-browser", action="store_true", help="do not open the browser")
    args = ap.parse_args(argv)

    claude_cmd = _split_cmd(args.claude_cmd) if args.claude_cmd else None
    if args.dry_run:
        return dry_run(claude_cmd)

    vault = KeyVault()
    if args.forget_key:
        try:
            print("Key removed from the system keyring." if vault.for_provider(args.forget_key).delete() else "No saved key found.")
            return 0
        except KeyVaultError as e:
            print(f"Keyring error: {e}")
            return 1
    if not (1024 <= args.port <= 65535):
        print("--port must be between 1024 and 65535")
        return 2
    from . import server

    return server.serve(
        project=args.project,
        port=args.port,
        vault=vault,
        codex_cmd=_split_cmd(args.codex_cmd) if args.codex_cmd else None,
        claude_cmd=claude_cmd or default_cli("claude"),
        permission_mode=args.permission_mode,
        open_browser=not args.no_browser,
    )


if __name__ == "__main__":
    sys.exit(main())

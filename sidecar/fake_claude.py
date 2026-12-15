"""Stand-in for `claude -p`, used by the tests, --dry-run and the page check. Never calls an API.

With `--output-format stream-json` it prints stream-json events (system/init first, then
assistant / user steps, then the result); otherwise one JSON result, as before.
With `--resume <session id>` it continues that session: the result's total_cost_usd is the
session's whole total, earlier runs included (as the real CLI reports it). Session totals are
kept in <temp>/fake_claude_sessions/<id>.json, never in the working folder.

Reads the prompt from stdin. A line `FAKE k=v k=v` in the prompt steers it:
  cost=0.42      cost of this run (default 0.01; nan, inf, -5 work too)
  sleep=2        seconds the run takes (stream-json: spread over the steps)
  steps=3        stream-json: number of tool steps (default 3)
  edit=a/b.txt   stream-json: one step is an Edit of this path (underscores stay)
  refuse_edit=p  stream-json: the last step is a Write of p that is refused (permission denied)
  tokens=1000    stream-json: input tokens per main-agent step (each step also has 50 out, 200 cache read)
  agents=2       stream-json: the main agent starts that many helpers (Task), each replies twice
                 on claude-haiku-5-5; the result carries modelUsage per model
  no_result=1    stream-json: print the steps but no result event, exit 0
  fail=1         report is_error true and exit 1
  echo_key=1     put ANTHROPIC_API_KEY in the result and on stderr (leak test)
  raw_key=1      print the key then 3970 x's as plain text, no JSON, exit 1 (leak test)
  echo_prompt=1  put the whole prompt in the result
  echo_env=A,B   put NAME=value for each named environment variable in the result
  echo_settings=1  put the --settings file's text and whether --strict-mcp-config was given in the result
  auth_error=1   act like a refused API key: 401 on stderr, is_error, no cost, exit 1
  grandchild=60  start a python that sleeps that many seconds holding stdout and stderr,
                 write its pid to grandchild.pid in the working folder, then go on
  make_jobs=2    write that many valid job files to .sidecar/queue/ under the working folder
  bad_jobs=1     write that many invalid job files there
  result=text    result text (underscores become spaces)
A resumed run reads FAKE lines from its new prompt only (default cost 0.01).
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import uuid


def _arg(name):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else None


def _session_file(sid):
    d = os.path.join(tempfile.gettempdir(), "fake_claude_sessions")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "".join(c for c in sid if c.isalnum() or c == "-") + ".json")


def _emit(obj):
    print(json.dumps(obj), flush=True)


def main() -> int:
    prompt = sys.stdin.read()
    opts: dict[str, str] = {}
    for line in prompt.splitlines():
        if line.startswith("FAKE "):
            for part in line[5:].split():
                k, _, v = part.partition("=")
                opts[k] = v
    stream = _arg("--output-format") == "stream-json"
    resume = _arg("--resume")
    model = _arg("--model")
    sid = resume or (f"fake-{uuid.uuid4()}" if stream else "fake-session")
    earlier = 0.0
    if resume:
        try:
            with open(_session_file(sid), encoding="utf-8") as f:
                earlier = float(json.load(f)["total"])
        except (OSError, ValueError, KeyError):
            earlier = 0.0
    if stream:
        _emit({"type": "system", "subtype": "init", "session_id": sid, "model": model, "tools": ["Read", "Edit", "Bash"], "cwd": os.getcwd()})
    if opts.get("grandchild"):
        g = subprocess.Popen(
            [sys.executable, "-c", f"import time; time.sleep({float(opts['grandchild'])})"],
            stdout=sys.stdout,
            stderr=sys.stderr,
        )
        with open("grandchild.pid", "w", encoding="utf-8") as f:
            f.write(str(g.pid))
    queue = os.path.join(".sidecar", "queue")
    for i in range(int(opts.get("make_jobs", "0"))):
        name = f"fakejob-{i}-{uuid.uuid4().hex[:8]}.md"
        with open(os.path.join(queue, name), "w", encoding="utf-8") as f:
            f.write(f"---\nmodel: haiku\neffort: low\nlane: main\ntitle: Fake job {i}\n---\nFAKE cost=0.01\nx\n")
    for i in range(int(opts.get("bad_jobs", "0"))):
        with open(os.path.join(queue, f"fakebad-{i}-{uuid.uuid4().hex[:8]}.md"), "w", encoding="utf-8") as f:
            f.write("not a job file\n")
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    sleep = float(opts.get("sleep", "0"))
    model_usage: dict[str, dict] = {}

    def assistant(mid, mdl, content, usage, parent=None):
        _emit({"type": "assistant", "session_id": sid, "parent_tool_use_id": parent, "message": {"id": mid, "model": mdl, "content": content, "usage": usage}})
        mu = model_usage.setdefault(mdl, {"inputTokens": 0, "outputTokens": 0, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0})
        mu["inputTokens"] += usage["input_tokens"]
        mu["outputTokens"] += usage["output_tokens"]
        mu["cacheReadInputTokens"] += usage["cache_read_input_tokens"]
        mu["cacheCreationInputTokens"] += usage["cache_creation_input_tokens"]

    if stream and opts.get("raw_key") != "1" and opts.get("auth_error") != "1":
        steps = max(0, int(opts.get("steps", "3")))
        helpers = max(0, int(opts.get("agents", "0")))
        per_step = int(opts.get("tokens", "1000"))
        edit = opts.get("edit")
        refuse = opts.get("refuse_edit")
        parts = steps + helpers
        for i in range(steps):
            tid = f"toolu_{uuid.uuid4().hex[:12]}"
            is_error, result = False, f"ok {i + 1}"
            if refuse and i == steps - 1:
                tool = {"type": "tool_use", "id": tid, "name": "Write", "input": {"file_path": refuse, "content": "x"}}
                is_error, result = True, f"Claude requested permissions to write to {refuse}, but you haven't granted it yet."
            elif edit and i == steps - 1:
                tool = {"type": "tool_use", "id": tid, "name": "Edit", "input": {"file_path": edit, "old_string": "a", "new_string": "b"}}
            elif i % 2 == 0:
                tool = {"type": "tool_use", "id": tid, "name": "Read", "input": {"file_path": f"src/file_{i}.py"}}
            else:
                tool = {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": f"python tools/check_{i}.py"}}
            text = {"type": "text", "text": f"Step {i + 1}: looking at part {i + 1}." + (f" key={key}" if opts.get("echo_key") == "1" else "")}
            usage = {"input_tokens": per_step + i, "output_tokens": 50, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 0}
            assistant(f"msg_{i}_{sid[-6:]}", model, [text, tool], usage)
            time.sleep(sleep / parts if parts else 0)
            _emit({"type": "user", "session_id": sid, "parent_tool_use_id": None, "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": result, "is_error": is_error}]}})
        # agents=N: the main agent starts N helpers (Task tool); each helper replies twice on Haiku.
        for h in range(helpers):
            tid = f"toolu_{uuid.uuid4().hex[:12]}"
            task = {"type": "tool_use", "id": tid, "name": "Task", "input": {"description": f"Check part {h + 1}", "subagent_type": "Explore", "prompt": "look"}}
            assistant(f"msg_task{h}_{sid[-6:]}", model, [task], {"input_tokens": 300, "output_tokens": 40, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0})
            for k in range(2):
                read = {"type": "tool_use", "id": f"toolu_{uuid.uuid4().hex[:12]}", "name": "Read", "input": {"file_path": f"docs/part_{h}_{k}.md"}}
                assistant(f"msg_h{h}_{k}_{sid[-6:]}", "claude-haiku-5-5", [read], {"input_tokens": 2000, "output_tokens": 120, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}, parent=tid)
            time.sleep(sleep / parts if parts else 0)
            _emit({"type": "user", "session_id": sid, "parent_tool_use_id": None, "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": "helper done", "is_error": False}]}})
        if not parts:
            time.sleep(sleep)
        if opts.get("no_result") == "1":
            return 0
    else:
        time.sleep(sleep)
    if opts.get("raw_key") == "1":
        print(key + "x" * 3970)
        return 1
    if opts.get("auth_error") == "1":
        print('Failed to authenticate. API Error: 401 {"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}', file=sys.stderr)
        print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "result": "Invalid API key - Please run /login", "session_id": sid}))
        return 1
    fail = opts.get("fail") == "1"
    text = opts.get("result", "Fake run finished. QUEUED: 1").replace("_", " ")
    if resume:
        first = next((ln for ln in prompt.splitlines() if ln.strip() and not ln.startswith("FAKE ")), "")
        text = f"Continued the session. You said: {first[:200]}"
    if opts.get("echo_prompt") == "1":
        text += "\n" + prompt
    for name in filter(None, opts.get("echo_env", "").split(",")):
        text += f"\n{name}={os.environ.get(name, '')}"
    if opts.get("echo_settings") == "1":
        path = _arg("--settings")
        try:
            with open(path, encoding="utf-8") as f:
                text += "\nsettings=" + f.read().strip()
        except (OSError, TypeError):
            text += f"\nsettings=(none: {path})"
        text += "\nstrict_mcp=" + ("yes" if "--strict-mcp-config" in sys.argv else "no")
    if opts.get("echo_key") == "1":
        text += f"\nkey={key}"
        print(f"stderr key={key}", file=sys.stderr)
    cost = float(opts.get("cost", "0.01"))
    total = earlier + cost if resume else cost
    if stream:
        try:
            with open(_session_file(sid), "w", encoding="utf-8") as f:
                json.dump({"total": total}, f)
        except (OSError, ValueError):
            pass
    out = {
        "type": "result",
        "subtype": "error_during_execution" if fail else "success",
        "is_error": fail,
        "result": text,
        "total_cost_usd": total,
        "duration_ms": 1234,
        "num_turns": 1,
        "session_id": sid,
        "model_flag": model,
    }
    if model_usage:
        out["modelUsage"] = model_usage
    if opts.get("refuse_edit"):
        out["permission_denials"] = [{"tool_name": "Write", "tool_use_id": "x", "tool_input": {"file_path": opts["refuse_edit"]}}]
    print(json.dumps(out), flush=True)
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())

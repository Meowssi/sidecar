"""Offline stand-in for codex exec --json and exec resume."""

import json
import os
import sys
import time
import uuid


def emit(kind, **data):
    print(json.dumps({"type": kind, **data}), flush=True)


args = sys.argv[1:]
assert args[:2] == ["exec", "--json"] and args[-1] == "-"
assert "--model" in args and "--max-budget-usd" not in args
assert "ANTHROPIC_API_KEY" not in os.environ and "OPENAI_API_KEY" not in os.environ
assert "OPENAI_BASE_URL" not in os.environ and "CLAUDE_CODE_OAUTH_TOKEN" not in os.environ
assert os.environ["CODEX_HOME"] and os.environ["CODEX_API_KEY"] not in args
prompt = sys.stdin.read()
assert "apply_patch" in prompt
resume = "resume" in args
sid = args[-2] if resume else str(uuid.uuid4())
if prompt.startswith("different thread"):
    sid = str(uuid.uuid4())
emit("thread.started", thread_id=sid)
emit("turn.started")
if prompt.startswith("restricted"):
    emit("turn.failed", error={"message": "400 Bad Request: codex_byok_restricted_by_api_credit_promo"})
    sys.exit(1)
if prompt.startswith("refused"):
    emit("turn.failed", error={"message": "Incorrect API key provided"})
    sys.exit(1)
emit("item.started", item={"type": "command_execution", "command": "pytest"})
if prompt.startswith("wait"):
    time.sleep(12)
emit("item.completed", item={"type": "file_change", "changes": [{"path": "docs/export.md", "kind": "update"}]})
payload = {"type": "item.completed", "item": {"type": "agent_message", "text": "Finished " + os.environ["CODEX_API_KEY"]}}
print(json.dumps(payload).replace("sk-", r"\u0073k-"), flush=True)
if prompt.startswith("broken"):
    emit("turn.completed")
    sys.exit(0)
n = 2 if resume else 1
emit("turn.completed", usage={"input_tokens": 10000 * n, "cached_input_tokens": 4000 * n,
                              "output_tokens": 1000 * n, "reasoning_output_tokens": 10 * n})

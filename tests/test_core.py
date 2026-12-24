"""Tests for sidecar/core.py. No network, no real key, no real keyring entry: a fake program
(sidecar/fake_claude.py) stands in for the Claude Code program, and keys live in memory."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sidecar import core  # noqa: E402

FAKE = [sys.executable, str(ROOT / "sidecar" / "fake_claude.py")]
KEY = "sk-ant-api03-TESTKEY-0123456789abcdefXYZ"


class FakeKeyring:
    """In-memory stand-in for the keyring module. Never touches the system keyring."""

    def __init__(self):
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service, user):
        return self.store.get((service, user))

    def set_password(self, service, user, value):
        self.store[(service, user)] = value

    def delete_password(self, service, user):
        del self.store[(service, user)]


def job_text(title="Job", model="sonnet", effort="medium", lane="main", body="Do it.", extra=""):
    return f"---\nmodel: {model}\neffort: {effort}\nlane: {lane}\ntitle: {title}\n{extra}---\n{body}\n"


def make(tmp_path, **kw):
    cap = kw.pop("cap", 190)  # the same cap on both keys, None keeps the saved ones
    kw.setdefault("caps", None if cap is None else dict.fromkeys(core.PROVIDERS, cap))
    kw.setdefault("cfg", core.Config())
    return core.Sidecar(root=tmp_path / core.STATE_DIR_NAME, repo=tmp_path, claude_cmd=FAKE, api_key=KEY, **kw)


def drop(w, job_id, text):
    (w.dirs["queue"] / f"{job_id}.md").write_text(text, encoding="utf-8")


def run_until_idle(w, limit=30.0):
    end = time.time() + limit
    while time.time() < end:
        w.tick()
        if not w.running and not list(w.dirs["queue"].glob("*.md")):
            return
        time.sleep(0.05)
    raise AssertionError("sidecar did not go idle")


def wait_for(cond, w, limit=20.0):
    end = time.time() + limit
    while time.time() < end:
        w.tick()
        if cond():
            return
        time.sleep(0.05)
    raise AssertionError("condition not met")


# One fake step on Sonnet: 1000 in x $2 + 50 out x $10 + 200 cache read x $0.10, per million.
def sonnet_steps(n):
    return (sum(1000 + i for i in range(n)) * 2.0 + 50 * n * 10.0 + 200 * n * 0.10) / 1_000_000


# ---------- basics ----------


def test_defaults():
    assert core.DEFAULT_PORT == 7840
    assert core.STATE_DIR_NAME == ".sidecar"
    assert core.KEYRING_SERVICE == "sidecar"


def test_parse_job_reads_front_matter_and_fills_defaults():
    job = core.parse_job(job_text(title="Fix the form", model="opus", extra="timeout_min: 15\n"))
    assert (job.model, job.effort, job.lane, job.title, job.timeout_min) == ("opus", "medium", "main", "Fix the form", 15)
    job = core.parse_job("---\ntitle: Short\n---\nDo it.\n")
    assert job.model == "sonnet" and job.effort == "medium" and job.lane == "main"


@pytest.mark.parametrize("text", [job_text(model="gpt"), job_text(effort="extreme"), "no front matter", job_text(body=""), job_text(extra="timeout_min: nan\n")])
def test_parse_job_rejects_bad_files(text):
    with pytest.raises(core.JobError):
        core.parse_job(text)


def test_bad_job_file_goes_to_failed(tmp_path):
    w = make(tmp_path)
    drop(w, "bad", "not a job")
    w.tick()
    assert (w.dirs["failed"] / "bad.md").exists()
    assert "no front matter" in w.job_info("bad")["meta"]["reason"]


def test_legacy_sonnet_job_only_routes_to_claude():
    legacy = "claude-sonnet-5-5"
    job = core.parse_job(job_text(model=legacy), default_provider="codex")
    assert (job.provider, job.model) == ("claude", "sonnet")
    for text in (job_text(model=legacy, extra="provider: codex\n"), job_text(model="claude-sonnet-unknown")):
        with pytest.raises(core.JobError):
            core.parse_job(text)


def test_legacy_rejection_exposes_only_the_validation_reason():
    text = ("---\nid: bad\nresult: rejected\ncost_usd: 0\n---\nBad job file: invalid model\n\n"
            "## File\n\n## Report\nThis heading belongs to the rejected input.")
    meta, sections = core.split_report(text)
    assert meta["reason"] == "Bad job file: invalid model" and not sections


def test_later_not_done_heading_does_not_override_completed_work(tmp_path):
    w = make(tmp_path)
    drop(w, "a", job_text(body="FAKE echo_prompt=1\nNot done:\nOptional checks outside scope."))
    drop(w, "b", job_text(body="FAKE result=**Not_done:**_Missing_a_check."))
    drop(w, "c", job_text(body="FAKE result=Not_done:_blocked refuse_edit=report.md"))
    drop(w, "d", job_text(body="FAKE result=Done.", extra="outputs: missing.md\n"))
    run_until_idle(w)
    assert w.job_info("a")["meta"]["result"] == "pass"
    assert w.job_info("b")["meta"]["result"] == "not_done"
    assert "refused" in w.job_info("c")["meta"]["reason"]
    assert "unchanged" in w.job_info("d")["meta"]["reason"]


def test_readme_for_claude_is_written(tmp_path):
    w = make(tmp_path)
    text = (w.root / "README-for-claude.md").read_text(encoding="utf-8")
    assert ".sidecar/queue/" in text and "spend cap" in text


# ---------- cost: measured from every token kind ----------


def test_cost_counts_every_token_kind_including_cache():
    """One reply with fresh input, output, cache reads and a 5-minute cache write."""
    usage = {
        "input_tokens": 2,
        "output_tokens": 300,
        "cache_read_input_tokens": 12000,
        "cache_creation_input_tokens": 53166,
        "cache_creation": {"ephemeral_5m_input_tokens": 53166, "ephemeral_1h_input_tokens": 0},
    }
    st = core.StreamState()
    st.feed({"type": "assistant", "message": {"id": "msg_test_1", "model": "claude-sonnet-5-5", "content": [], "usage": usage}}, 0.0)
    want = (2 * 2.0 + 300 * 10.0 + 12000 * 0.10 + 53166 * 2.5) / 1_000_000
    cost, priced = st.counted_cost()
    assert priced and cost == pytest.approx(want)
    t = st.tokens()
    assert t["in"] == 2 + 12000 + 53166 and t["out"] == 300


def test_unsplit_cache_write_counts_at_the_dearer_one_hour_rate():
    t = core.usage_tokens({"input_tokens": 2, "cache_creation_input_tokens": 1000})
    assert t["cache_write_1h"] == 1000 and t["cache_write_5m"] == 0
    assert core.price_tokens("claude-sonnet-5-5", t) == pytest.approx((2 * 2.0 + 1000 * 4.0) / 1_000_000)


def test_same_message_counted_once():
    st = core.StreamState()
    msg = {"id": "msg_test_2", "model": "claude-sonnet-5-5", "content": [], "usage": {"input_tokens": 10, "output_tokens": 5}}
    st.feed({"type": "assistant", "message": msg}, 0.0)
    st.feed({"type": "assistant", "message": msg}, 0.1)
    assert st.tokens()["input"] == 10 and st.tokens()["output"] == 5


def test_result_model_usage_is_used_when_it_holds_more():
    st = core.StreamState()
    st.feed({"type": "assistant", "message": {"id": "msg_test_3", "model": "claude-sonnet-5-5", "content": [], "usage": {"input_tokens": 100, "output_tokens": 10}}}, 0.0)
    st.feed({"type": "result", "modelUsage": {"claude-sonnet-5-5": {"inputTokens": 100, "outputTokens": 400, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}}}, 1.0)
    cost, priced = st.job_cost()
    assert priced and cost == pytest.approx((100 * 2.0 + 400 * 10.0) / 1_000_000)


def test_unknown_model_is_charged_at_the_worst_case_price():
    assert core.price_key("claude-mystery-9") is None
    assert core.price_tokens("claude-mystery-9", {k: 1000 for k in core.TOKEN_KEYS}) is None
    st = core.StreamState()
    st.feed({"type": "assistant", "message": {"id": "msg_test_4", "model": "claude-mystery-9", "content": [], "usage": {"input_tokens": 10, "output_tokens": 5}}}, 0.0)
    cost, priced = st.counted_cost()
    wc = dict(zip(core.TOKEN_KEYS, core.WORST_CASE))
    assert priced is False
    assert cost == pytest.approx((10 * wc["input"] + 5 * wc["output"]) / 1_000_000)
    assert cost > 0
    assert st.agent_rows()[0]["cost"] is None  # the page says "price unknown"


def test_aliases_price_at_the_dearest_model_of_their_family():
    t = {k: 1_000_000 for k in core.TOKEN_KEYS}
    for alias, full in (("opus", "claude-opus-5"), ("sonnet", "claude-sonnet-5-5"), ("haiku", "claude-haiku-5-5")):
        assert core.price_tokens(alias, t) == pytest.approx(core.price_tokens(full, t))


def test_finished_job_is_charged_from_tokens_not_its_reported_dollars(tmp_path):
    w = make(tmp_path)
    drop(w, "j1", job_text(body="FAKE cost=0.42\nWrite the thing."))
    run_until_idle(w)
    assert (w.dirs["done"] / "j1.md").exists()
    assert w.spent == pytest.approx(sonnet_steps(3))
    assert sum(core.ledger_by_provider(w.ledger).values()) == pytest.approx(sonnet_steps(3), abs=1e-4)
    state = json.loads((w.root / "state.json").read_text(encoding="utf-8"))
    assert state["spent"] == pytest.approx(sonnet_steps(3))


# ---------- the cap ----------


def test_no_cap_means_nothing_starts(tmp_path):
    w = make(tmp_path, cap=None)
    drop(w, "j", job_text())
    w.tick()
    assert not w.running and "cap" in w.blocked_reason().lower()


def test_cap_stops_new_jobs(tmp_path):
    w = make(tmp_path, cap=190)
    w.state["key_spent"]["claude"] = 190.0
    drop(w, "j", job_text())
    w.tick()
    assert not w.running and w.cap_reached
    assert (w.dirs["queue"] / "j.md").exists()


def test_under_one_dollar_of_room_starts_nothing(tmp_path):
    w = make(tmp_path, cap=190)
    w.state["key_spent"]["claude"] = 189.5
    drop(w, "j", job_text())
    w.tick()
    assert not w.running and w.cap_reached


def test_cap_counts_live_cost_and_stops_a_running_job(tmp_path):
    """Spent $18.90 of a $20 cap; each step costs about $0.50 (100k tokens on Opus). The third step
    passes the cap while the job runs, so Sidecar stops it and charges what it used."""
    w = make(tmp_path, cap=20)
    w.state["key_spent"]["claude"] = w.state["spent"] = 18.9
    drop(w, "big", job_text(model="opus", body="FAKE tokens=100000 steps=6 sleep=6\nx"))
    w.tick()
    assert "big" in w.running
    end = time.time() + 25
    while time.time() < end and (w.running or list(w.dirs["queue"].glob("*.md"))):
        w.tick()
        time.sleep(0.05)
    meta = core.split_report((w.dirs["failed"] / "big.md").read_text(encoding="utf-8"))[0]
    assert meta["result"] == "cap_lowered"
    assert core.SESSION_RE.match(meta["session_id"])
    assert 20.0 <= w.spent < 20.0 + 0.6  # at most one step past the cap
    assert w.cap_reached


def test_build_command_passes_room_as_safety_stop_and_never_the_key():
    job = core.parse_job(job_text(model="opus", effort="high"))
    cmd = core.build_command(["claude"], job, room=5.0)
    assert cmd[0] == "claude" and "-p" in cmd
    assert cmd[cmd.index("--output-format") + 1] == "stream-json"
    assert cmd[cmd.index("--model") + 1] == "opus"
    assert cmd[cmd.index("--max-budget-usd") + 1] == "5.00"
    assert "Bash(git push *)" in cmd and "Bash(git commit *)" in cmd
    assert KEY not in " ".join(cmd)


# ---------- the key ----------


@pytest.mark.parametrize("provider", core.PROVIDERS)
def test_child_git_uses_selected_project_without_worktrees(tmp_path, monkeypatch, provider):
    launcher, selected = tmp_path / "launcher", tmp_path / "selected"
    for folder in (launcher, selected):
        subprocess.run(["git", "init", "-q", str(folder)], check=True)
    monkeypatch.setenv("GIT_DIR", str(launcher / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(launcher))
    monkeypatch.setenv("GIT_INDEX_FILE", str(launcher / ".git" / "index"))
    env = core.child_env("fake", provider, tmp_path / "fake-home")
    assert "GIT_INDEX_FILE" not in env
    actual = subprocess.check_output(["git", "rev-parse", "--show-toplevel"], cwd=selected, env=env, text=True)
    assert Path(actual.strip()).resolve() == selected.resolve()


def test_child_env_has_key_and_drops_competing_credentials(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    env = core.child_env(KEY)
    assert env["ANTHROPIC_API_KEY"] == KEY
    assert "ANTHROPIC_AUTH_TOKEN" not in env and "CLAUDE_CODE_USE_BEDROCK" not in env
    assert env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"


def test_key_never_written_or_printed(tmp_path, capsys):
    w = make(tmp_path)
    drop(w, "leak", job_text(body="FAKE echo_key=1\nShow the key."))
    drop(w, "leakfail", job_text(body="FAKE echo_key=1 fail=1\nShow the key."))
    run_until_idle(w)
    w.log(f"a log line that names {KEY}")
    print(json.dumps(w.page_state()))
    out = capsys.readouterr()
    assert KEY not in out.out and KEY not in out.err
    for f in w.root.rglob("*"):
        if f.is_file():
            assert KEY not in f.read_text(encoding="utf-8", errors="replace"), f
    assert core.REDACTED in (w.dirs["done"] / "leak.md").read_text(encoding="utf-8")  # the child got it


def test_redact():
    assert core.redact(f"a {KEY} b", KEY) == f"a {core.REDACTED} b"
    assert core.redact("plain", KEY) == "plain"


def test_key_vault_uses_the_given_backend_only():
    kr = FakeKeyring()
    v = core.KeyVault(service="sidecar-test", backend=kr)
    assert v.get() is None
    v.set("dummy-value-123")
    assert v.get() == "dummy-value-123"
    assert ("sidecar-test", core.KEYRING_USER) in kr.store
    assert v.delete() is True and v.get() is None and v.delete() is False


# ---------- restart ----------


def test_restart_recovers_a_running_job_and_keeps_its_session(tmp_path):
    """Sidecar dies mid-job: the next start moves the job to failed/ as interrupted, charges the
    tokens its log shows and keeps the session id for Continue."""
    w = make(tmp_path)
    drop(w, "j", job_text(body="FAKE steps=4 sleep=20\nx"))
    wait_for(lambda: "j" in w.running and w.running["j"].live.msgs, w)
    run = w.running["j"]
    sid = run.live.session_id
    side = json.loads((w.dirs["running"] / "j.run.json").read_text(encoding="utf-8"))
    assert "brief" in side
    run.killed = True
    w._kill_run(run)
    run.thread.join(15)
    assert (w.dirs["running"] / "j.md").exists()
    w2 = make(tmp_path, cap=None)
    meta = core.split_report((w2.dirs["failed"] / "j.md").read_text(encoding="utf-8"))[0]
    assert meta["result"] == "interrupted" and meta["session_id"] == sid
    assert "counted from tokens" in meta["cost_usd"]
    assert w2.spent == pytest.approx(sonnet_steps(1))
    assert w2.state["key_spent"] == {"claude": w2.spent, "codex": 0}
    assert not list(w2.dirs["running"].iterdir())
    w2.continue_job("j")
    assert core.parse_job((w2.dirs["queue"] / "j.md").read_text(encoding="utf-8"), "j").resume == sid


def test_bad_state_file_falls_back_to_defaults(tmp_path):
    root = tmp_path / core.STATE_DIR_NAME
    root.mkdir()
    (root / "state.json").write_text('{"spent": NaN, "cap": -4}', encoding="utf-8")
    w = make(tmp_path, cap=None)
    assert w.total_cap is None and w.state["spent"] == 0.0 and w.page_state()["headroom"] == 0.0


# ---------- jobs at once ----------


def _peak_running(w, n_jobs, limit=40.0):
    peak, end = 0, time.time() + limit
    while time.time() < end:
        w.tick()
        peak = max(peak, len(w.running))
        if not w.running and not list(w.dirs["queue"].glob("*.md")):
            return peak
        time.sleep(0.05)
    raise AssertionError("sidecar did not go idle")


def test_jobs_at_once_defaults_to_three_and_one_runs_serially(tmp_path):
    w = make(tmp_path, cfg=core.Config(lanes={"main": 8}))
    assert w.state["parallel"] == core.DEFAULT_PARALLEL == 3
    w.set_parallel(1)
    for i in range(3):
        drop(w, f"s{i}", job_text(body="FAKE steps=2 sleep=1\nx"))
    assert _peak_running(w, 3) == 1
    assert len(list(w.dirs["done"].glob("s*.md"))) == 3


def test_jobs_at_once_three_runs_three_together_across_lanes(tmp_path):
    """Total cap across lanes: two lanes of 8 still run at most 3; a lane limit still holds on top."""
    w = make(tmp_path, cfg=core.Config(lanes={"main": 8, "side": 8}))
    for i in range(5):
        drop(w, f"p{i}", job_text(lane="main" if i % 2 else "side", body="FAKE steps=2 sleep=2\nx"))
    assert _peak_running(w, 5) == 3
    assert len(list(w.dirs["done"].glob("p*.md"))) == 5
    w2 = make(tmp_path / "lanes", cfg=core.Config(lanes={"main": 2}))
    for i in range(3):
        drop(w2, f"q{i}", job_text(body="FAKE steps=2 sleep=2\nx"))
    assert _peak_running(w2, 3) == 2  # lane limit 2 under jobs at once 3


def test_each_start_rechecks_room_against_running_jobs(tmp_path):
    """$2.50 of room, jobs at once 3: one job runs up its cost, so a second start sees less room."""
    w = make(tmp_path, cap=20)
    w.state["key_spent"]["claude"] = 17.5
    drop(w, "a", job_text(model="opus", body="FAKE tokens=100000 steps=6 sleep=12\nx"))
    wait_for(lambda: "a" in w.running and w.live_cost() >= 1.6, w)
    drop(w, "b", job_text(body="x"))
    w.tick()
    try:
        assert "b" not in w.running and w.waiting_room
    finally:
        w.kill_all()


@pytest.mark.parametrize("bad", [0, 11, -1, 2.5, "3", None, True])
def test_jobs_at_once_rejects_bad_values(tmp_path, bad):
    w = make(tmp_path)
    with pytest.raises(ValueError):
        w.set_parallel(bad)
    assert w.state["parallel"] == 3


def test_jobs_at_once_survives_restart_and_bad_saved_values(tmp_path):
    w = make(tmp_path)
    w.set_parallel(7)
    assert json.loads((w.root / "state.json").read_text(encoding="utf-8"))["parallel"] == 7
    w2 = make(tmp_path, cap=None)
    assert w2.state["parallel"] == 7 and w2.page_state()["parallel"] == 7
    (w2.root / "state.json").write_text('{"parallel": 99}', encoding="utf-8")
    assert make(tmp_path, cap=None).state["parallel"] == 3


# ---------- README-for-claude and the "Get set up" message ----------


def test_readme_for_claude_explains_format_folders_and_start(tmp_path):
    make(tmp_path)
    text = (tmp_path / core.STATE_DIR_NAME / "README-for-claude.md").read_text(encoding="utf-8")
    for must in ("only after the owner clicks Start", ".sidecar/queue/", ".sidecar/done/", ".sidecar/failed/", "title", "timeout_min", "outputs"):
        assert must in text, must


def test_setup_prompt_has_absolute_paths_and_the_rules(tmp_path):
    root = tmp_path / core.STATE_DIR_NAME
    text = core.setup_prompt(tmp_path, root, "http://127.0.0.1:7840")
    assert text.startswith(f"Sidecar project: {tmp_path}\n")
    for must in ("http://127.0.0.1:7840", str(root / "queue"), str(root / "README-for-claude.md"), str(root / "done"), str(root / "failed")):
        assert must in text, must
    assert "only after I click Start" in text and "spend cap" in text and "anything else in .sidecar" in text
    assert len(text.replace(str(tmp_path), "")) < 600  # short apart from the paths


def test_setup_leaves_delegation_and_routing_to_the_active_session(tmp_path):
    text = core.setup_prompt(tmp_path, tmp_path / core.STATE_DIR_NAME, "http://127.0.0.1:7840")
    assert "wrong project" in text
    assert "decide what to delegate" in text and "without waiting for me to ask" in text
    assert "Choose the provider, model and effort per job or use the defaults" in text
    assert "independent jobs in parallel when useful" in text
    assert not any(field in text for field in ("provider:", "model:", "effort:"))
    guide = core.readme_for_claude()
    assert "provider: claude" in guide and "provider: codex" in guide


# ---------- config ----------


def test_config_example_loads(tmp_path):
    example = ROOT / "sidecar.toml.example"
    (tmp_path / "sidecar.toml").write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    cfg = core.load_config(tmp_path)
    assert cfg.lanes and cfg.default_model in core.MODELS


def test_config_rejects_unknown_settings(tmp_path):
    (tmp_path / "sidecar.toml").write_text('surprise = 1\n', encoding="utf-8")
    with pytest.raises(core.ConfigError):
        core.load_config(tmp_path)


# ---------- command line ----------


def test_dry_run_runs_and_exits():
    r = subprocess.run([sys.executable, "-m", "sidecar", "--dry-run"], cwd=ROOT, capture_output=True, text=True, timeout=90)
    assert r.returncode == 0, r.stderr
    assert "Spent" in r.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object")
def test_children_die_when_sidecar_process_dies():
    import ctypes

    code = textwrap.dedent(
        f"""
        import os, subprocess, sys
        sys.path.insert(0, {str(ROOT)!r})
        from sidecar import core
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        job = core.WinJob.for_process(p)
        print(p.pid, flush=True)
        os._exit(0)
        """
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    pid = int(r.stdout.strip())
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    h = k32.OpenProcess(0x00100000, False, pid)
    if h:
        try:
            assert k32.WaitForSingleObject(ctypes.c_void_p(h), 10000) == 0
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    assert os.name == "nt"


def test_usage_totals_time_and_tokens_in_and_out(tmp_path):
    w = make(tmp_path)
    recs = [
        {"time": "2099-01-01T10:00:00", "id": "a", "title": "A", "model": "sonnet", "cost": 0.5, "priced": True, "duration_s": 30.0,
         "tokens": {"input": 10, "output": 5, "cache_read": 100, "cache_write_5m": 1, "cache_write_1h": 2}},
        {"time": "2099-01-01T10:05:00", "id": "a", "title": "A", "model": "sonnet", "cost": 0.25, "priced": True, "duration_s": 12.5,
         "tokens": {"input": 4, "output": 6, "cache_read": 0, "cache_write_5m": 0, "cache_write_1h": 0}},
        {"time": "2099-01-01T10:06:00", "id": "b", "title": "B", "model": "haiku", "cost": float("nan"), "priced": False, "duration_s": "x",
         "tokens": {"input": 1, "output": 1}},
    ]
    w.usage_file.write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    u = w.usage()
    assert u["runs"] == 3 and u["seconds"] == 42.5
    a = next(j for j in u["per_job"] if j["id"] == "a")
    assert a["runs"] == 2 and a["seconds"] == 42.5 and a["in"] == 117 and a["out"] == 11 and a["cost"] == 0.75
    b = next(j for j in u["per_job"] if j["id"] == "b")
    assert b["cost"] == 0.0 and b["worst_case"] is True and b["seconds"] == 0.0


FAKE_CODEX = [sys.executable, str(ROOT / "tests" / "fake_codex.py")]
OPENAI = "sk-test-only-openai-0123456789"
CODEX_COST = (6000 * 0.75 + 4000 * 0.075 + 1000 * 4.50) / 1_000_000


def codex_job(body="Work"):
    return f"---\nprovider: codex\nmodel: gpt-5.4-mini\ntitle: Document exports\n---\n{body}\n"


def test_provider_routing(tmp_path):
    (tmp_path / "sidecar.toml").write_text('default_provider="codex"\ncodex_model="gpt-5.3-codex"\ncodex_effort="high"\n')
    cfg = core.load_config(tmp_path)
    bare = "---\ntitle: Test\n---\nDo it."
    job = core.parse_job(bare, cfg=cfg)
    assert (job.provider, job.model, job.effort) == ("codex", "gpt-5.3-codex", "high")
    assert core.parse_job(job_text(), cfg=cfg).provider == "claude"
    assert core.parse_job(job_text(model="gpt-5.4-mini")).provider == "codex"
    assert core.parse_job(codex_job(), cfg=cfg, default_provider="claude").provider == "codex"
    for name in ("gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna"):
        assert core.parse_job(job_text(model=name)).provider == "codex" and name in core.PRICES
    for bad in ("provider: other", "provider: codex\nmodel: sonnet", "provider: codex\neffort: max",
                "provider: claude\nmodel: gpt-5.4-mini", "resume: --last"):
        with pytest.raises(core.JobError):
            core.parse_job(bare.replace("title:", bad + "\ntitle:"))
    w = make(tmp_path)
    drop(w, "bare", bare)
    assert w.page_state()["queued"][0]["provider"] == "claude"
    w.set_provider("codex")
    assert make(tmp_path).page_state()["queued"][0]["provider"] == "codex"


def test_parallel_sessions_and_cost(tmp_path, monkeypatch):
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.setenv(name, "dummy-inherited")
    env = core.child_env(KEY)
    assert env["ANTHROPIC_API_KEY"] == KEY
    assert "OPENAI_API_KEY" not in env and "CODEX_API_KEY" not in env
    w = make(tmp_path, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    drop(w, "c", job_text(body="FAKE steps=1 sleep=0.6"))
    drop(w, "x", codex_job())
    w.tick()
    assert {r["provider"] for r in w.page_state()["workers"]} == {"claude", "codex"}
    w.set_key("sk-new-fake", "codex")
    run_until_idle(w)
    assert w.spent == pytest.approx(CODEX_COST + sonnet_steps(1))
    assert {j["provider"] for j in w.jobs() if j["ok"]} == {"codex", "claude"}
    info = w.job_info("x")
    tokens = core.replay_log(w.log_path("x")).tokens()
    assert tokens["in"] == 10000 and tokens["cache_read"] == 4000 and tokens["out"] == 1000
    assert info["meta"]["session_id"] != w.job_info("c")["meta"]["session_id"]
    assert "docs/export.md" in w.handover("x") and "Codex session" in w.handover("x")
    assert "[REDACTED]" in info["sections"]["Report"]
    for f in w.root.rglob("*"):
        if f.is_file():
            assert OPENAI.encode() not in f.read_bytes()
    assert OPENAI not in json.dumps(w.page_state())


def test_codex_resume_charges_only_new_usage_and_retry_is_fresh(tmp_path):
    w = make(tmp_path, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    drop(w, "x", codex_job())
    run_until_idle(w)
    sid = w.job_info("x")["meta"]["session_id"]
    w = make(tmp_path, codex_cmd=FAKE_CODEX, openai_key=OPENAI, cap=None)
    w.continue_job("x", "Continue")
    assert w.page_state()["queued"][0]["provider"] == "codex"
    run_until_idle(w)
    assert w.job_info("x")["meta"]["session_id"] == sid
    assert core.replay_log(w.log_path("x")).tokens()["in"] == 10000
    assert w.spent == pytest.approx(2 * CODEX_COST)
    w.retry("x")
    run_until_idle(w)
    assert w.job_info("x")["meta"]["session_id"] != sid
    assert w.spent == pytest.approx(3 * CODEX_COST)


def test_unavailable_provider_does_not_block_other_jobs(tmp_path):
    w = make(tmp_path, codex_cmd=FAKE_CODEX)
    drop(w, "a", codex_job("refused"))
    drop(w, "b", job_text())
    wait_for(lambda: bool(w.job_info("b")), w)
    assert w.page_state()["queued"][0]["blocked"]
    w.set_key(OPENAI, "codex")
    run_until_idle(w)
    assert w.job_info("a")["meta"]["result"] == "auth_error"
    assert w.refused == {"codex"} and not w.paused
    drop(w, "c", codex_job())
    drop(w, "d", job_text())
    wait_for(lambda: bool(w.job_info("d")), w)
    assert w.page_state()["queued"][0]["id"] == "c"
    w.set_key("sk-replacement-fake", "codex")
    run_until_idle(w)
    assert w.job_info("c")["meta"]["result"] == "pass"


def test_codex_promo_restriction_is_not_an_invalid_key(tmp_path):
    w = make(tmp_path, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    drop(w, "a", codex_job("restricted"))
    drop(w, "b", job_text())
    run_until_idle(w)
    assert not w.refused and not w.paused
    assert w.job_info("b")["meta"]["result"] == "pass"
    meta = w.job_info("a")["meta"]
    assert meta["result"] == "fail" and meta["reason"] == core.codex.CREDIT_GUIDANCE
    assert "provider: openai" in meta["reason"]
    assert w.spent == pytest.approx(sonnet_steps(3))
    old = ("---\nprovider: codex\nresult: fail\nreason: Failed\n---\n"
           "## Report\nError code codex_byok_restricted_by_api_credit_promo")
    assert core.split_report(old)[0]["reason"] == core.codex.CREDIT_GUIDANCE
    assert core.split_report(old.replace("codex_byok", "other"))[0]["reason"] == "Failed"


def test_stop_codex_independently_and_keep_session(tmp_path):
    w = make(tmp_path, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    drop(w, "a", codex_job("wait"))
    drop(w, "b", job_text(body="FAKE sleep=1"))
    wait_for(lambda: "a" in w.running and w.running["a"].live.session_id, w)
    assert w.stop_job("a")
    run_until_idle(w)
    assert w.job_info("b")["meta"]["result"] == "pass"
    meta = w.job_info("a")["meta"]
    assert meta["result"] == "stopped" and meta["session_id"] and "uncounted" in meta["cost_usd"]


def test_codex_usage_required_and_shared_limit(tmp_path):
    w = make(tmp_path, codex_cmd=FAKE_CODEX, openai_key=OPENAI, caps={"claude": 0.5, "codex": 1.0})
    w.set_parallel(1)
    drop(w, "a", codex_job())
    w.tick()
    drop(w, "b", job_text())
    assert w.lane_count("main") == 1
    wait_for(lambda: not w.running, w)
    assert w.page_state()["queued"][0]["provider"] == "claude"
    assert "Anthropic cap" in w.page_state()["queued"][0]["budget_wait"]
    w.set_key_cap("claude", 10)
    w.set_key_cap("codex", 10)
    drop(w, "bad", codex_job("broken"))
    run_until_idle(w)
    assert w.job_info("bad")["meta"]["result"] == "fail"
    assert w.job_info("b")["meta"]["result"] == "pass"


def test_key_caps_skip_only_exhausted_runner_and_survive_restart(tmp_path):
    w = make(tmp_path, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    w.set_key_cap("codex", 1)
    drop(w, "x", codex_job())
    run_until_idle(w)
    assert w.key_room("codex") == pytest.approx(1 - CODEX_COST)
    w.set_key_cap("codex", 0.01)
    w = make(tmp_path, cap=None, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    w.set_key("sk-test-replacement", "codex")
    drop(w, "a", codex_job())
    drop(w, "b", job_text())
    wait_for(lambda: bool(w.job_info("b")), w)
    state = w.page_state()
    assert state["queued"][0]["key_limited"] and state["queued"][0]["id"] == "a"
    assert state["providers"]["codex"]["used"] == pytest.approx(CODEX_COST)
    assert state["providers"]["claude"]["used"] == pytest.approx(sonnet_steps(3))
    assert not w.cap_reached
    w.set_key_cap("codex", 5)
    run_until_idle(w)
    assert w.spent == pytest.approx(2 * CODEX_COST + sonnet_steps(3))
    assert w.job_info("a")["meta"]["result"] == "pass"


def test_lower_key_cap_stops_only_its_running_jobs(tmp_path):
    w = make(tmp_path, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    w.set_key_cap("claude", 1.25)
    drop(w, "c", job_text(body="FAKE steps=3 tokens=100000 sleep=12"))
    drop(w, "x", codex_job("wait"))
    try:
        wait_for(lambda: w.live_cost("claude") > 0 and "x" in w.running, w)
        assert w.running["c"].room == 1.25
        assert w.page_state()["providers"]["claude"]["used"] > 0.1
        w.set_key_cap("claude", 0.10)
        assert w.running["c"].killed and not w.running["x"].killed
        wait_for(lambda: "c" not in w.running, w)
        meta = w.job_info("c")["meta"]
        assert meta["result"] == "cap_lowered" and "Anthropic spend cap" in meta["reason"]
        assert not w.cap_reached and w.key_room("claude") <= 0
        assert w.page_state()["providers"]["codex"]["used"] == 0
    finally:
        w.kill_all()


def test_key_caps_backfill_existing_ledger_and_reset_with_project(tmp_path):
    w = make(tmp_path, cap=3)
    core.append_ledger(w.ledger, "c", "sonnet", 0.25, 1, "pass")
    core.append_ledger(w.ledger, "x", "gpt-5.3-codex", 0.15, 1, "interrupted")
    w = make(tmp_path, cap=None)
    assert w.state["key_spent"] == {"claude": 0.25, "codex": 0.15}
    w.set_key_cap("claude", 0.25)
    assert w.key_room("claude") == 0
    w.start_fresh()
    w = make(tmp_path, cap=None)
    assert w.key_room("claude") == 0.25
    assert w.state["key_spent"] == {"claude": 0, "codex": 0}
    assert w.spent == 0 and sum(core.ledger_by_provider(w.ledger).values()) == pytest.approx(0.40)


def test_a_job_gets_the_room_under_its_own_cap(tmp_path):
    w = make(tmp_path, caps={"claude": 2, "codex": 10})
    drop(w, "c", job_text())
    w.tick()
    assert w.running["c"].room == 2
    run_until_idle(w)
    cmd = core.build_command(["claude"], core.parse_job(job_text()), room=1.239)
    assert cmd[cmd.index("--max-budget-usd") + 1] == "1.23"


def test_codex_config_protects_state_and_anchored_paths():
    import tomllib

    config = tomllib.loads(core.codex.config(("/secrets/**", "/package-lock.json")))
    assert config["approval_policy"] == "never" and config["model_auto_compact_token_limit"] < 272_000
    paths = config["permissions"]["sidecar"]["filesystem"][":workspace_roots"]
    assert paths["."] == "write" and paths[".sidecar"] in {"deny", "read"}
    assert all(paths[p] == "read" for p in ("secrets", "package-lock.json", ".git", "sidecar.toml"))
    assert "*KEY*" in config["shell_environment_policy"]["exclude"]


def test_codex_restart_preserves_dispatched_runner(tmp_path):
    w = make(tmp_path, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    w.set_provider("codex")
    drop(w, "x", "---\ntitle: Untagged\n---\nwait")
    wait_for(lambda: "x" in w.running and w.running["x"].live.session_id, w)
    run = w.running["x"]
    sid = run.live.session_id
    w.set_provider("claude")
    w.stop_job("x")
    run.thread.join(15)
    w2 = make(tmp_path, cap=None)
    meta = w2.job_info("x")["meta"]
    assert meta["result"] == "interrupted" and meta["session_id"] == sid
    assert meta["provider"] == "codex" and meta["model"] == core.codex.DEFAULT_MODEL
    w2.continue_job("x")
    assert w2.page_state()["queued"][0]["provider"] == "codex"


def test_cli_resolution_does_not_search_current_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "bin"
    folder.mkdir()
    name = "codex.cmd" if os.name == "nt" else "codex"
    local = tmp_path / name
    local.touch(mode=0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", "bin", str(folder)]))
    assert core.default_cli("codex") == []
    installed = folder / name
    installed.touch(mode=0o755)
    assert core.default_cli("codex") == [str(installed)]


def test_missing_cli_is_a_local_failure(tmp_path):
    w = make(tmp_path, codex_cmd=[], openai_key=OPENAI)
    drop(w, "x", codex_job())
    run_until_idle(w)
    info = w.job_info("x")
    assert info["meta"]["result"] == "error"
    assert "codex on PATH" in info["sections"]["Stderr (last 40 lines)"]
    assert w.spent == 0 and not w.refused


def test_wrong_codex_thread_cannot_replace_session_usage(tmp_path):
    w = make(tmp_path, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    drop(w, "x", codex_job())
    run_until_idle(w)
    sid = w.job_info("x")["meta"]["session_id"]
    w.continue_job("x", "different thread")
    assert not w.page_state()["jobs"]  # only one row while a follow-up is queued
    run_until_idle(w)
    info = w.job_info("x")
    assert info["meta"]["result"] == "fail" and info["meta"]["session_id"] == sid
    assert "expected session" in info["sections"]["Report"]
    assert w.spent == pytest.approx(3 * CODEX_COST)
    w.continue_job("x", "Continue on the original thread")
    run_until_idle(w)
    assert w.spent == pytest.approx(4 * CODEX_COST)


@pytest.fixture
def checkouts(tmp_path, monkeypatch):
    project = tmp_path / "project"
    claude = tmp_path / "claude edits"
    codex = tmp_path / "codex edits"
    roots = {project, claude, codex}
    for folder in roots:
        folder.mkdir()
        (folder / ".git").touch()
    monkeypatch.setattr(core, "git_roots", lambda cwd: roots if cwd in roots else set())
    (project / "sidecar.toml").write_text('[worktrees]\nclaude = "../claude edits"\ncodex = "../codex edits"\n')
    return project, claude, codex


def test_worktree_validation(checkouts):
    project, claude, codex = checkouts
    assert core.load_config(project).worktrees == {"claude": claude, "codex": codex}
    unrelated = project.parent / "unrelated"
    unrelated.mkdir()
    (unrelated / ".git").touch()
    for settings in ([], {"other": "somewhere"}, {"claude": 1}, {"codex": "."}, {"codex": "nested"},
                     {"claude": "../unrelated"}, {"codex": "../missing"},
                     {"claude": str(codex), "codex": str(codex)}):
        with pytest.raises(core.ConfigError):
            core.load_worktrees(project, settings)


def test_parallel_worktrees_same_output_and_shared_spend(checkouts, monkeypatch):
    project, claude, codex = checkouts
    # Simulate two agents editing the same relative path, each in its own checkout.
    script = """
import json, os, pathlib, sys, time
sys.stdin.read()
assert 'GIT_DIR' not in os.environ and 'GIT_WORK_TREE' not in os.environ
codex = sys.argv[1] == 'exec'
pathlib.Path("result.txt").write_text("codex" if codex else "claude")
time.sleep(.2)
if codex:
    print(json.dumps(dict(type="thread.started", thread_id="thread-one")))
    print(json.dumps(dict(type="item.completed", item=dict(type="agent_message", text="done"))))
    print(json.dumps(dict(type="turn.completed", usage=dict(input_tokens=10000, output_tokens=1000))))
else:
    print(json.dumps(dict(type="result", result="done", session_id="claude-one",
                         modelUsage=dict(sonnet=dict(inputTokens=10000, outputTokens=1000)))))
"""
    cmd = [sys.executable, "-c", script]
    monkeypatch.setenv("GIT_DIR", "some-other-repo")
    monkeypatch.setenv("GIT_WORK_TREE", str(project))
    w = make(project, cfg=None, codex_cmd=cmd, openai_key=OPENAI)
    w.claude_cmd = cmd
    for runner in core.PROVIDERS:
        drop(w, runner, f"---\nprovider: {runner}\ntitle: Edit\noutputs: result.txt\n---\nDo it.")
    w.tick()
    assert {j["worktree"] for j in w.page_state()["workers"]} == {str(codex), str(claude)}
    run_until_idle(w)
    assert not (project / "result.txt").exists()
    for name, folder in w.cfg.worktrees.items():
        assert (folder / "result.txt").read_text() == name
        meta = w.job_info(name)["meta"]
        assert meta["result"] == "pass" and meta["worktree"] == str(folder)
        assert str(folder) in w.handover(name)
        assert not (folder / core.STATE_DIR_NAME).exists()
    assert w.spent == pytest.approx(0.035 + 0.030)
    assert w.usage()["runs"] == 2


def test_lost_checkout_keeps_job_queued_and_other_runner_works(checkouts):
    project, _, codex = checkouts
    w = make(project, cfg=None, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    (codex / ".git").unlink()
    drop(w, "a", codex_job())
    drop(w, "b", job_text())
    wait_for(lambda: bool(w.job_info("b")), w)
    assert not w.running and w.page_state()["queued"][0]["worktree_block"]
    (codex / ".git").touch()
    run_until_idle(w)
    assert w.job_info("a")["meta"]["worktree"] == str(codex)


def test_worktree_serialization_and_followup_after_restart(checkouts):
    project, _, codex = checkouts
    w = make(project, cfg=None, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    drop(w, "a", codex_job())
    drop(w, "b", codex_job())
    w.tick()
    assert len(w.running) == 1 and len(w.queued_files()) == 1
    run_until_idle(w)
    w.continue_job("a", "Again")
    other = make(project, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    other.tick()
    assert not other.running
    assert str(codex) in other.page_state()["queued"][0]["worktree_block"]
    with pytest.raises(ValueError, match="checkout"):
        other.retry("b")
    restored = make(project, cfg=None, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    run_until_idle(restored)
    assert restored.job_info("a")["meta"]["continued"] == "yes"


# ---------- accounting and reports under trouble ----------


def reply(mid, text="hi", model="claude-sonnet-5-5"):
    return {"type": "assistant", "message": {"id": mid, "model": model, "content": [{"type": "text", "text": text}],
                                             "usage": {"input_tokens": 1000, "output_tokens": 50}}}


def test_current_models_are_priced():
    for model in ("claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2"):
        assert core.price_key(model) == model


def test_totals_can_be_read_while_events_arrive():
    st, errors, done = core.StreamState(), [], threading.Event()

    def read():
        while not done.is_set():
            try:
                st.job_cost(), st.tokens(), st.agent_rows()
            except Exception as e:
                errors.append(e)
                return

    readers = [threading.Thread(target=read) for _ in range(3)]
    for r in readers:
        r.start()
    for i in range(3000):
        st.feed(reply(f"m{i}"), 0.0)
    done.set()
    for r in readers:
        r.join(10)
    assert not errors
    assert st.job_cost()[0] == pytest.approx(3000 * (1000 * 2.0 + 50 * 10.0) / 1_000_000)


def test_replay_counts_a_reply_holding_a_unicode_line_separator(tmp_path):
    w = make(tmp_path)
    for i, text in enumerate(("a\u2028b", "a\x85b", "plain")):
        w.write_log("j", reply(f"m{i}", text))
    assert len(core.replay_log(w.log_path("j")).msgs) == 3


def test_locked_ledger_still_counts_spend_and_catches_up(tmp_path, monkeypatch):
    w = make(tmp_path)
    write = core.append_ledger

    def locked(*args, **kw):
        raise PermissionError("in use")

    monkeypatch.setattr(core, "append_ledger", locked)
    drop(w, "j", job_text())
    run_until_idle(w)
    assert w.job_info("j")["meta"]["result"] == "pass" and w.report_path("j").parent.name == "done"
    assert w.spent == pytest.approx(sonnet_steps(3))
    assert make(tmp_path, cap=None).spent == pytest.approx(sonnet_steps(3))
    owed = (w.root / "state.json").read_bytes()
    monkeypatch.setattr(core, "append_ledger", write)
    for _ in range(2):  # a restart pays what is owed; a crash before noting it does not pay twice
        (w.root / "state.json").write_bytes(owed)
        w = make(tmp_path, cap=None)
        w.tick()
        assert [r["id"] for r in core.read_ledger(w.ledger)] == ["j"] and w.usage()["runs"] == 1
        assert not w.state["pending"] and w.spent == pytest.approx(sonnet_steps(3))


def test_bad_file_name_is_rejected_under_an_id_the_page_can_open(tmp_path):
    w = make(tmp_path)
    drop(w, "my job.v2", job_text())
    w.tick()
    assert not w.running and "file name" in w.job_info("my-job-v2")["meta"]["reason"]


def test_rejected_file_never_replaces_a_finished_report(tmp_path):
    w = make(tmp_path)
    drop(w, "j", job_text())
    run_until_idle(w)
    for _ in range(2):  # a second rejection reuses the first one's place
        drop(w, "j", "not a job")
        w.tick()
    assert w.job_info("j")["meta"]["result"] == "pass"
    assert w.job_info("j-2")["meta"]["result"] == "rejected" and not w.job_info("j-3")
    drop(w, "j-2", job_text())
    run_until_idle(w)
    assert w.job_info("j-2")["meta"]["result"] == "pass"
    assert not (w.dirs["failed"] / "j-2.md").exists()


def test_job_list_follows_changed_reports_and_counts_past_the_page_limit(tmp_path):
    w = make(tmp_path)
    for i in range(85):
        core.atomic_write(w.dirs["done"] / f"r{i}.md", f"---\ntitle: Old {i}\nresult: pass\n---\n")
    s = w.page_state()
    assert len(s["jobs"]) == 80 and s["counts"]["done"] == 85
    core.atomic_write(w.dirs["done"] / "r3.md", "---\ntitle: Changed title\nresult: pass\n---\n")
    assert w.page_state()["jobs"][0]["title"] == "Changed title"
    (w.dirs["done"] / "r3.md").unlink()
    assert w.page_state()["counts"]["done"] == 84


def crashed(w, job_id):
    """Put a finished job's files back as a crash before the cleanup would have left them."""
    w.dirs["running"].joinpath(f"{job_id}.md").write_text(job_text(), encoding="utf-8")


def test_crash_around_the_charge_counts_a_run_exactly_once(tmp_path, monkeypatch):
    w = make(tmp_path)
    notes = {}
    charge = w._charge
    monkeypatch.setattr(w, "_charge", lambda *a: (notes.update(side=w._sidecar("j").read_text()), charge(*a)))
    drop(w, "j", job_text())
    run_until_idle(w)
    before = json.loads((w.root / "state.json").read_text())
    for charged in (True, False):  # died after the charge, then died just before it
        if not charged:
            w.ledger.unlink()
            w.usage_file.unlink()
            state = {**before, "spent": 0, "key_spent": {}, "charged": []}
            (w.root / "state.json").write_text(json.dumps(state), encoding="utf-8")
        crashed(w, "j")
        w._sidecar("j").write_text(notes["side"], encoding="utf-8")
        w2 = make(tmp_path, cap=None)
        assert w2.spent == pytest.approx(sonnet_steps(3))
        assert len(core.read_ledger(w2.ledger)) == 1 and w2.usage()["runs"] == 1
        assert w2.job_info("j")["meta"]["result"] == "pass" and not list(w2.dirs["running"].iterdir())


def test_recovery_never_copies_raw_output(tmp_path):
    w = make(tmp_path)
    crashed(w, "j")
    old_key = "sk-ant-api03-OLD-REPLACED-KEY-000000"
    (w.dirs["tmp"] / "j.out").write_text(old_key, encoding="utf-8")
    w2 = make(tmp_path, cap=None)
    assert old_key not in w2.report_path("j").read_text(encoding="utf-8")


def test_recovered_codex_turn_is_not_charged_again_by_a_follow_up(tmp_path):
    w = make(tmp_path, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    drop(w, "x", codex_job())
    run_until_idle(w)
    sid = w.job_info("x")["meta"]["session_id"]
    usage = w.codex_home("x") / f"usage-{sid}.json"
    totals = json.loads(usage.read_text())
    usage.unlink()
    w.report_path("x").unlink()
    (w.dirs["running"] / "x.md").write_text(codex_job(), encoding="utf-8")
    w2 = make(tmp_path, cap=None, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    assert json.loads(usage.read_text()) == totals and w2.job_info("x")["meta"]["session_id"] == sid


def test_unreadable_state_is_not_replaced_with_defaults(tmp_path, monkeypatch):
    make(tmp_path, cap=7)
    state = tmp_path / core.STATE_DIR_NAME / "state.json"
    before = state.read_bytes()
    read = Path.read_text

    def locked(self, *args, **kw):
        if self.name == "state.json":
            raise PermissionError("in use")
        return read(self, *args, **kw)

    monkeypatch.setattr(Path, "read_text", locked)
    with pytest.raises(PermissionError):
        make(tmp_path, cap=None)
    assert state.read_bytes() == before


def test_cache_write_split_reported_late_is_counted_once():
    st = core.StreamState()
    for usage in ({"cache_creation_input_tokens": 1000},
                  {"cache_creation_input_tokens": 1000, "cache_creation": {"ephemeral_5m_input_tokens": 1000}}):
        st.feed({"type": "assistant", "message": {"id": "m", "model": "claude-sonnet-5-5", "content": [], "usage": usage}}, 0.0)
    assert st.job_cost()[0] == pytest.approx(1000 * 2.5 / 1_000_000)


def test_exactly_one_dollar_of_room_starts_a_job(tmp_path):
    w = make(tmp_path, cap=2.01)
    w.state["key_spent"]["claude"] = 1.01
    drop(w, "j", job_text())
    w.tick()
    assert "j" in w.running
    run_until_idle(w)


def test_missing_usage_holds_only_the_openai_cap(tmp_path):
    w = make(tmp_path, cap=10, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    drop(w, "j", job_text(body="FAKE sleep=20"))
    drop(w, "x", codex_job("wait"))
    wait_for(lambda: len(w.running) == 2, w)
    w.state["key_spent"]["codex"], w.state["unconfirmed"] = 9.0, 1.25
    w.tick()
    assert w.running["x"].killed and not w.running["j"].killed and not w.cap_reached
    w.kill_all()


def test_retry_after_a_follow_up_keeps_the_declared_outputs(tmp_path):
    w = make(tmp_path)
    drop(w, "j", job_text(extra="outputs: a.md, b.md\n"))
    run_until_idle(w)
    for _ in range(2):
        w.continue_job("j", "more")
        assert core.parse_job((w.dirs["queue"] / "j.md").read_text(), "j").outputs == ()
        run_until_idle(w)
    w.retry("j")
    assert core.parse_job((w.dirs["queue"] / "j.md").read_text(), "j").outputs == ("a.md", "b.md")


def test_output_check_compares_contents(tmp_path):
    p = tmp_path / "a.md"
    assert core._fingerprint(p) is None
    p.write_text("same")
    before = core._fingerprint(p)
    os.utime(p, (1, 1))
    assert core._same_print(before, core._fingerprint(p))
    p.write_text("new")
    assert not core._same_print(before, core._fingerprint(p))


def test_output_that_cannot_be_read_is_not_a_change(tmp_path, monkeypatch):
    w = make(tmp_path)
    (tmp_path / "a.md").write_text("x")
    answers = iter(("digest", core.UNREADABLE))
    monkeypatch.setattr(core, "_fingerprint", lambda p: next(answers))
    drop(w, "j", job_text(extra="outputs: a.md\n"))
    run_until_idle(w)
    meta = w.job_info("j")["meta"]
    assert meta["result"] == "not_done" and "could not be read" in meta["reason"]


def test_retry_outputs_cannot_widen_a_new_job():
    with pytest.raises(core.JobError):
        core.parse_job(job_text(extra="retry_outputs: b.md\n"))


def test_rejected_name_avoids_running_and_queued_jobs(tmp_path):
    w = make(tmp_path)
    w.set_parallel(1)
    drop(w, "my-job", job_text(body="FAKE sleep=5"))
    w.tick()
    drop(w, "my-job-2", job_text())
    drop(w, "my job", job_text())
    w._reject(w.dirs["queue"] / "my job.md", "bad name")
    assert w.job_info("my-job-3")["meta"]["result"] == "rejected"
    w.kill_all()


def test_front_matter_needs_a_whole_closing_line():
    with pytest.raises(core.JobError):
        core.parse_job("---\ntitle: x\n---oops\nDo it.\n")
    assert core.parse_job("---\ntitle: x\n---\n--- a rule\n").body == "--- a rule\n"


def test_stop_before_launch_starts_nothing(tmp_path, monkeypatch):
    w = make(tmp_path)
    env = core.child_env

    def stop_first(*args):
        w.running["j"].killed = True
        return env(*args)

    monkeypatch.setattr(core, "child_env", stop_first)
    monkeypatch.setattr(core.subprocess, "Popen", lambda *a, **k: pytest.fail("launched"))
    drop(w, "j", job_text())
    run_until_idle(w)
    assert w.job_info("j")["meta"]["result"] == "killed" and not w.spent


def test_handover_has_the_report_and_only_this_session(tmp_path):
    w = make(tmp_path)
    drop(w, "j", job_text(body="FAKE edit=old.md result=first"))
    run_until_idle(w)
    drop(w, "j", job_text(body="FAKE edit=new.md result=second"))
    run_until_idle(w)
    w.continue_job("j", "FAKE steps=1\nthanks")
    run_until_idle(w)
    text = w.handover("j")
    assert "new.md" in text and "old.md" not in text and "You said: thanks" in text


@pytest.mark.skipif(os.name != "nt", reason="sidecar.cmd is for Windows")
def test_windows_launcher_never_runs_a_python_from_the_current_folder(tmp_path):
    for name in ("python.cmd", "python.bat"):
        (tmp_path / name).write_text("@echo PLANTED\n")
    env = {**os.environ, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]}
    out = subprocess.run(["cmd", "/c", str(ROOT / "sidecar.cmd"), "--help"], cwd=tmp_path, env=env,
                         stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert "PLANTED" not in out.stdout and "--project" in out.stdout


def test_launcher_settings_do_not_reach_jobs(monkeypatch):
    monkeypatch.setenv("NoDefaultCurrentDirectoryInExePath", "1")
    assert "NODEFAULTCURRENTDIRECTORYINEXEPATH" in {k.upper() for k in core.child_env(KEY)}  # the user's own
    monkeypatch.setenv("SIDECAR_LAUNCHER", "1")
    assert not {"NODEFAULTCURRENTDIRECTORYINEXEPATH", "SIDECAR_LAUNCHER"} & {k.upper() for k in core.child_env(KEY)}


@pytest.mark.parametrize("restart", (True, False))
def test_running_files_stay_until_the_charge_is_saved(tmp_path, monkeypatch, restart):
    w = make(tmp_path)
    drop(w, "j", job_text())
    write = core.atomic_write

    def locked(path, text):
        if path.name == "state.json":
            raise PermissionError("in use")
        write(path, text)

    monkeypatch.setattr(core, "atomic_write", locked)
    run_until_idle(w)
    assert w.spent == pytest.approx(sonnet_steps(3)) and not core.read_ledger(w.ledger)
    assert (w.dirs["running"] / "j.md").exists() and w._sidecar("j").exists()
    w.retry("j")
    w.tick()
    assert not w.running  # the retry waits for the files to go
    (w.dirs["queue"] / "j.md").unlink()
    monkeypatch.setattr(core, "atomic_write", write)
    if restart:
        w = make(tmp_path, cap=None)
        assert w.job_info("j")["meta"]["result"] == "pass"
    w.tick()
    w.tick()
    assert not list(w.dirs["running"].iterdir()) and not w.state["pending"]
    assert len(core.read_ledger(w.ledger)) == 1 and w.usage()["runs"] == 1
    if not restart:
        assert make(tmp_path, cap=None).spent == pytest.approx(sonnet_steps(3))


@pytest.mark.parametrize("restart", (True, False))
def test_spend_counts_when_no_report_can_be_written(tmp_path, monkeypatch, restart):
    w = make(tmp_path)
    drop(w, "j", job_text())
    write = core.atomic_write

    def full(path, text):
        if path.parent.name in ("done", "failed"):
            raise OSError("disk full")
        write(path, text)

    monkeypatch.setattr(core, "atomic_write", full)
    run_until_idle(w)
    assert w.spent == pytest.approx(sonnet_steps(3)) and len(core.read_ledger(w.ledger)) == 1
    drop(w, "j ", job_text()) if os.name != "nt" else drop(w, "j!", job_text())
    w.tick()
    assert "j" not in [r["id"] for r in w.jobs()] and w._unwritten["j"][0].parent.name == "done"
    if restart:  # still unwritable: the spend is known, so other jobs may start
        w = make(tmp_path, cap=None)
        assert not w._unrecovered
    monkeypatch.setattr(core, "atomic_write", write)
    w.tick()
    w.tick()
    assert w.job_info("j")["meta"]["result"] == ("interrupted" if restart else "pass")
    assert w.spent == pytest.approx(sonnet_steps(3)) and len(core.read_ledger(w.ledger)) == 1
    assert not list(w.dirs["running"].iterdir())


def test_outputs_are_read_outside_the_scheduler(tmp_path, monkeypatch):
    w = make(tmp_path)
    seen = []
    monkeypatch.setattr(core, "_fingerprint", lambda p: seen.append(threading.current_thread()) or str(len(seen)))
    drop(w, "j", job_text(extra="outputs: a.md\n"))
    run_until_idle(w)
    assert len(seen) == 2 and threading.current_thread() not in seen
    assert w.job_info("j")["meta"]["result"] == "pass"


def test_rejections_that_share_an_id_are_both_kept(tmp_path):
    w = make(tmp_path)
    for name in ("my job", "my.job", "my job"):
        drop(w, name, job_text(body=f"Brief of {name}"))
        w.tick()
    assert "Brief of my job" in w.report_path("my-job").read_text()
    assert "Brief of my.job" in w.report_path("my-job-2").read_text()
    assert not w.report_path("my-job-3")


def test_owed_records_wait_for_a_locked_usage_file(tmp_path, monkeypatch):
    w = make(tmp_path)
    drop(w, "j", job_text())
    save = w.save_state
    saves = []
    monkeypatch.setattr(w, "save_state", lambda: (save(), saves.append((w.root / "state.json").read_bytes())))
    run_until_idle(w)
    owed = next(s for s in saves if json.loads(s)["pending"])  # crash: written, but not noted as written
    (w.root / "state.json").write_bytes(owed)
    read = Path.read_text

    def locked(self, *a, **kw):
        if self.name == "usage.jsonl":
            raise PermissionError("in use")
        return read(self, *a, **kw)

    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", locked)
        w = make(tmp_path, cap=None)
        w.tick()
        assert w.page_state()["owed"] == 2
    w.tick()
    assert w.page_state()["owed"] == 0
    assert len(core.read_ledger(w.ledger)) == 1 and w.usage()["runs"] == 1


def test_recovery_keeps_a_finished_runs_result_and_duration(tmp_path):
    w = make(tmp_path)
    core.atomic_write(w.dirs["done"] / "j.md", "---\nid: j\nresult: pass\ncost_usd: 0.2500 (counted)\nduration_s: 12.5\n---\n")
    crashed(w, "j")
    w = make(tmp_path, cap=None)
    assert core.read_ledger(w.ledger)[0]["cost_usd"] == "0.250000"  # its log is gone, its report is not
    row = json.loads(w.usage_file.read_text())
    assert row["result"] == "pass" and row["duration_s"] == 12.5


def test_recovery_waits_for_a_locked_log(tmp_path, monkeypatch):
    w = make(tmp_path)
    drop(w, "j", job_text())
    run_until_idle(w)
    before = json.loads((w.root / "state.json").read_text())
    w.ledger.unlink()
    w.usage_file.unlink()
    (w.root / "state.json").write_text(json.dumps({**before, "spent": 0, "key_spent": {}, "charged": []}))
    crashed(w, "j")
    opened = Path.open

    def locked(self, *a, **kw):
        if self == w.log_path("j") and "a" not in str(a):
            raise PermissionError("in use")
        return opened(self, *a, **kw)

    with monkeypatch.context() as m:
        m.setattr(Path, "open", locked)
        w = make(tmp_path, cap=None)
        w.started = True
        drop(w, "k", job_text())
        w.tick()
        assert not w.spent and not w.running and (w.dirs["running"] / "j.md").exists()
        s = w.page_state()
        assert s["status"] == "waiting for room" and "(j)" in s["blocked"] and "(j)" in s["alert"]
    (w.dirs["queue"] / "k.md").unlink()
    w.tick()
    assert w.spent == pytest.approx(sonnet_steps(3)) and not list(w.dirs["running"].iterdir())
    assert w.job_info("j")["meta"]["result"] == "pass"


def test_a_run_id_is_kept_while_its_running_file_is_held(tmp_path, monkeypatch):
    w = make(tmp_path)
    live = core.StreamState()
    unlink = Path.unlink

    def held(self, *a, **kw):
        if self.name == "j.md":
            raise PermissionError("in use")
        unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", held)
    crashed(w, "j")
    w._sidecar("j").write_text(json.dumps({"run_id": "held"}))
    w._charge("held", "j", "J", "claude", "sonnet", "pass", 1.0, live, 0.5, True, "")
    for i in range(core.CHARGED_KEPT + 5):
        w._charge(f"r{i}", f"x{i}", "X", "claude", "sonnet", "pass", 1.0, live, 0.0, True, "")
    assert "held" in w.state["charged"] and len(w.state["charged"]) == core.CHARGED_KEPT + 1
    w = make(tmp_path, cap=None)
    assert w.spent == pytest.approx(0.5) and "held" in w.state["charged"]


def test_linked_outputs_are_never_opened(tmp_path, monkeypatch):
    w = make(tmp_path)
    seen = {}
    monkeypatch.setattr(core, "_fingerprint", lambda p, contents=True: seen.update({p.name: contents}) or "x")
    real = Path.resolve
    outside = {"out.md": tmp_path.parent / "secret", "state.md": w.root / "state.json", "other.md": tmp_path / "sub" / ".sidecar" / "x"}  # stands in for links
    monkeypatch.setattr(Path, "resolve", lambda self, *a, **kw: outside.get(self.name) or real(self, *a, **kw))
    job = core.parse_job(job_text(extra="outputs: a.md, out.md, state.md, other.md\n"), "j", w.cfg)
    w._output_prints(core.Run(job=job, path=tmp_path / "j.md", cwd=tmp_path, started=0.0, run_id="r", room=1.0))
    assert seen == {"a.md": True, "out.md": False, "state.md": False, "other.md": False}
    monkeypatch.undo()
    p = tmp_path / "a.md"
    p.write_text("x")
    monkeypatch.setattr(Path, "open", lambda *a, **k: pytest.fail("opened"))
    assert core._fingerprint(p, contents=False)[0] == ""


def test_a_cut_off_record_does_not_swallow_the_next_one(tmp_path):
    w = make(tmp_path)
    w.usage_file.write_text('{"time": "2026')
    core.append_ledger(w.ledger, "old", "sonnet", 0.1, 1.0, "pass")
    with w.ledger.open("a", newline="") as f:
        f.write("2099-01-01T00:00:00,cut,sonnet,99.0,1")
    drop(w, "j", job_text())
    run_until_idle(w)
    assert w.usage()["runs"] == 1
    assert [r["id"] for r in core.read_ledger(w.ledger)] == ["old", "j"]
    assert core.ledger_by_provider(w.ledger)["claude"] < 99


def test_older_runs_without_an_id_are_charged_once(tmp_path, monkeypatch):
    w = make(tmp_path)
    drop(w, "j", job_text())
    run_until_idle(w)
    spent = w.spent
    crashed(w, "j")
    unlink = Path.unlink

    def held(self, *a, **kw):
        if self.name == "j.md":
            raise PermissionError("in use")
        unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", held)
    for _ in range(2):
        assert make(tmp_path, cap=None).spent == pytest.approx(spent * 2)  # the old run, once


def test_recovery_reads_a_log_once_while_another_file_is_held(tmp_path, monkeypatch):
    w = make(tmp_path)
    crashed(w, "j")
    write, replay, reads = core.atomic_write, core.replay_log, []

    def held(path, text):
        if path.parent.name == "failed":
            raise PermissionError("in use")
        write(path, text)

    monkeypatch.setattr(core, "replay_log", lambda *a, **k: reads.append(1) or replay(*a, **k))
    monkeypatch.setattr(core, "atomic_write", held)
    w = make(tmp_path, cap=None)
    for _ in range(3):
        w.tick()
    assert len(reads) == 1 and (w.dirs["running"] / "j.md").exists()
    monkeypatch.setattr(core, "atomic_write", write)
    w.tick()
    assert w.job_info("j")["meta"]["result"] == "interrupted" and not w._replays


def test_a_start_that_fails_leaves_no_mark_and_a_cut_line_keeps_runs_apart(tmp_path, monkeypatch):
    w = make(tmp_path)
    drop(w, "j", job_text())
    run_until_idle(w)
    log = w.log_path("j")
    with log.open("a", encoding="utf-8", newline="") as f:
        f.write('{"t": 1, "e": {"ty')
    w.retry("j")
    move = core.move_job

    def held(*a):
        raise PermissionError("in use")

    monkeypatch.setattr(core, "move_job", held)
    w.tick()
    size = log.stat().st_size
    w.tick()
    assert log.stat().st_size == size and not w.running
    monkeypatch.setattr(core, "move_job", move)
    run_until_idle(w)
    assert len(core.replay_log(log).msgs) == 3
    assert w.spent == pytest.approx(2 * sonnet_steps(3))


@pytest.mark.parametrize("start", ("", "time,id,mo", "time,id,model,cost_usd,duration_s,result"))
def test_a_ledger_cut_off_in_its_header_is_started_again(tmp_path, start):
    p = tmp_path / "ledger.csv"
    p.write_text(start)
    core.append_ledger(p, "j", "sonnet", 0.5, 1.0, "pass")
    assert core.ledger_by_provider(p)["claude"] == 0.5


def test_a_row_that_landed_before_the_write_failed_is_not_added_again(tmp_path, monkeypatch):
    w = make(tmp_path)
    write, failed = core.append_ledger, []

    def lands_then_fails(*args):
        write(*args)
        if not failed:
            failed.append(1)
            raise OSError("flush failed")

    monkeypatch.setattr(core, "append_ledger", lands_then_fails)
    drop(w, "j", job_text())
    run_until_idle(w)
    w.tick()
    assert failed and len(core.read_ledger(w.ledger)) == 1 and w.usage()["runs"] == 1 and not w.state["pending"]


def test_caps_hold_while_record_files_fail(tmp_path, monkeypatch):
    w = make(tmp_path)
    checked = []
    monkeypatch.setattr(w, "_cap_check", lambda: checked.append(1))
    monkeypatch.setattr(w, "_write_records", lambda: 1 / 0)
    w.safe_tick()
    assert checked
    stat = Path.stat

    def broken(self, **kw):
        if self.name in ("ledger.csv", "usage.jsonl"):
            raise PermissionError("no access")
        return stat(self, **kw)

    monkeypatch.setattr(Path, "stat", broken)
    assert w._record_sizes() == [0, 0]


def test_a_hard_linked_output_is_not_read(tmp_path):
    p = tmp_path / "a.md"
    p.write_text("x")
    before = core._fingerprint(p)
    os.link(p, tmp_path / "b.md")
    assert before[0] and not core._fingerprint(p)[0]
    assert core._same_print(before, core._fingerprint(p))  # a new link alone is not an edit


def test_a_report_with_a_cost_releases_the_recovered_hold(tmp_path):
    w = make(tmp_path)
    for cost, held in (("0.2500", 0), ("0.0000", 3)):
        core.atomic_write(w.dirs["failed"] / "j.md", f"---\nid: j\nresult: fail\ncost_usd: {cost}\n---\n")
        crashed(w, "j")
        w._sidecar("j").write_text(json.dumps({"run_id": cost, "provider": "openai", "reserved": 3}))
        assert make(tmp_path, cap=None).state["unconfirmed"] == held


@pytest.mark.parametrize("old, new", [
    ({"cap": 200, "key_caps": {"claude": 200, "codex": 200}}, {"claude": 200, "codex": 200}),
    ({"cap": 20, "key_caps": {"claude": 200, "codex": 5}}, {"claude": 20, "codex": 5}),
    ({"cap": 20, "key_caps": {}}, {"claude": 20, "codex": None}),
    ({"cap": 20, "provider": "openai"}, {"claude": None, "codex": 20}),
    ({"cap": 20, "key_caps": {"codex": 5}}, {"claude": None, "codex": 5}),
    ({"cap": None, "key_caps": {"codex": 5}, "spent": 3}, {"claude": None, "codex": None}),
])
def test_an_older_project_total_becomes_key_caps_and_never_allows_more_per_key(tmp_path, old, new):
    w = make(tmp_path, cap=None)
    (w.root / "state.json").write_text(json.dumps({"count_since": "2026-01-01", **old}))
    for _ in range(2):  # and stays the same after it was saved in the new form
        w = make(tmp_path, cap=None)
        assert w.state["key_caps"] == new
    assert w.total_cap == (sum(v or 0 for v in new.values()) or None)


def test_total_is_the_caps_added_up_and_a_key_needs_its_own(tmp_path):
    w = make(tmp_path, caps={"claude": 200}, codex_cmd=FAKE_CODEX, openai_key=OPENAI)
    drop(w, "x", codex_job())
    w.tick()
    assert not w.running and "Set the OpenAI cap" in w.page_state()["queued"][0]["budget_wait"]
    drop(w, "c", job_text(body="FAKE sleep=3"))
    w.tick()
    w.tick()
    assert set(w.running) == {"c"} and not w.waiting_room  # the Claude job holds no OpenAI money
    w.set_key_cap("codex", 200)
    assert w.page_state()["cap"] == w.page_state()["headroom"] == 400
    run_until_idle(w)
    assert w.job_info("x")["meta"]["result"] == "pass"
    assert w.page_state()["headroom"] == pytest.approx(400 - w.spent)


def test_removing_a_cap_stops_that_keys_jobs_and_keeps_the_count(tmp_path):
    w = make(tmp_path)
    w.state["key_spent"]["claude"] = w.state["spent"] = 4.0
    drop(w, "j", job_text(body="FAKE sleep=20"))
    wait_for(lambda: "j" in w.running and w.running["j"].proc, w)
    since = w.state["count_since"]
    for p in core.PROVIDERS:
        w.set_key_cap(p, None)
    assert w.running["j"].killed
    w.kill_all()
    w = make(tmp_path, cap=None)
    assert w.total_cap is None and w.spent >= 4 and "cap" in w.blocked_reason()
    w.set_key_cap("claude", 5)
    assert w.state["count_since"] == since and w.key_room("claude") <= 1


def test_claude_jobs_share_a_cap_at_the_same_time(tmp_path):
    w = make(tmp_path, cap=20)
    for i in "ab":
        drop(w, i, job_text(body="FAKE sleep=5"))
    w.tick()
    assert set(w.running) == {"a", "b"}
    w.kill_all()


def test_start_fresh_resets_counts_and_keeps_everything_else(tmp_path, monkeypatch):
    w = make(tmp_path)
    for i in "ab":
        drop(w, i, job_text())
    run_until_idle(w)
    drop(w, "bad", "not a job")
    w.tick()
    w.state["unconfirmed"] = 2.0
    w.paused = True
    drop(w, "next", job_text())
    since, rows = w.state["count_since"], len(core.read_ledger(w.ledger))
    save = w.save_state
    monkeypatch.setattr(w, "save_state", lambda: (_ for _ in ()).throw(PermissionError()))
    with pytest.raises(ValueError, match="Nothing was reset"):
        w.start_fresh(2.0)
    assert w.spent > 0 and len(w.jobs()) == 3 and w.state["unconfirmed"] == 2
    monkeypatch.setattr(w, "save_state", save)
    for stale in ({"since": "2026-01-01"}, {"finished": 2}, {"finished": "3"}, {"since": 5}):
        with pytest.raises(ValueError):
            w.start_fresh(2.0, **stale)
    assert w.spent > 0 and len(w.jobs()) == 3
    assert "3 finished jobs" in w.start_fresh(2.0, since, 3)
    for w in (w, make(tmp_path, cap=None)):
        s = w.page_state()
        assert s["spent"] == s["unconfirmed"] == 0 and not s["jobs"] and s["cap"] == 380
        assert s["count_since"] > since and [q["id"] for q in s["queued"]] == ["next"]
        assert w.usage()["runs"] == 0
    assert len(core.read_ledger(w.ledger)) == rows and len(list(w.dirs["history"].iterdir())) == 3


def test_start_fresh_refuses_linked_folders_and_held_files(tmp_path):
    from test_page import link_folder

    w = make(tmp_path)
    drop(w, "j", job_text())
    run_until_idle(w)
    spent = w.spent
    w._ended["j"] = ("r", w.dirs["running"])  # a folder cannot be unlinked, like a held file
    with pytest.raises(ValueError, match="holds"):
        w.start_fresh()
    w._ended.clear()
    outside = tmp_path / "notes"
    outside.mkdir()
    (outside / "mine.md").write_text("x")
    w.dirs["failed"].rmdir()
    link_folder(w.dirs["failed"], outside)
    with pytest.raises(ValueError, match="without links"):
        w.start_fresh()
    assert (outside / "mine.md").exists() and w.spent == spent and w.report_path("j")


def test_a_key_and_its_cap_must_match_before_start(tmp_path):
    w = make(tmp_path, caps={"codex": 5})
    assert w.status_word() == "needs setup" and not w.page_state()["usable"]
    assert "no spend cap" in w.blocked_reason()
    w.set_key_cap("claude", 10)
    w.set_key_cap("codex", None)
    w.state["unconfirmed"] = 5.0
    assert w.page_state()["usable"] and w.page_state()["headroom"] == 10


def test_start_fresh_waits_for_running_jobs(tmp_path):
    w = make(tmp_path)
    drop(w, "j", job_text(body="FAKE sleep=20"))
    w.tick()
    with pytest.raises(ValueError, match="running jobs"):
        w.start_fresh()
    w.kill_all()


def test_openai_cache_writes_are_priced():
    def cost(model, usage, previous=None):
        ev = core.codex.event({"type": "turn.completed", "usage": usage}, model, "Done", previous or {})
        st = core.StreamState()
        st.feed(ev, 0.0)
        return ev, st.job_cost()

    usage = {"input_tokens": 1_000_000, "cached_input_tokens": 400_000, "output_tokens": 0}
    ev, got = cost("gpt-6.2-sol", {**usage, "cache_write_input_tokens": 100_000})
    assert got == (pytest.approx(0.5 * 2 + 0.4 * 0.1 + 0.1 * 2.5), True)
    twice = {k: 2 * v for k, v in usage.items()}
    assert cost("gpt-6.2-sol", {**twice, "cache_write_input_tokens": 200_000}, ev["codex_totals"])[1] == got
    assert cost("gpt-6.2-sol", usage)[1][0] == pytest.approx(0.4 * 0.1 + 0.6 * 2.5)  # not reported: the dearer rate
    for bad in ([], "", False, -1, 700_000):
        assert cost("gpt-6.2-sol", {**usage, "cache_write_input_tokens": bad})[1][0] == pytest.approx(0.4 * 0.1 + 0.6 * 2.5)
    high = {"input": 600_000, "cache": 400_000, "output": 0, "write": 500_000}  # the write total then falls
    ev, got = cost("gpt-6.2-sol", {**twice, "cache_write_input_tokens": 100_000}, high)
    assert got[0] == pytest.approx(0.4 * 0.1 + 0.6 * 2.5) and ev["codex_totals"]["write"] is None
    first = cost("gpt-6.2-sol", usage)[0]["codex_totals"]  # then reported: valid, and never under the bill
    assert cost("gpt-6.2-sol", {**twice, "cache_write_input_tokens": 100_000}, first)[1][0] == pytest.approx(0.4 * 0.1 + 0.6 * 2.5)
    assert cost("gpt-5.4-mini", usage)[1][0] == pytest.approx(0.4 * 0.075 + 0.6 * 0.75)
    old = {"input": 600_000, "cache": 400_000, "output": 0}  # saved by an earlier version
    assert cost("gpt-5.4-mini", twice, old)[1][0] == pytest.approx(0.4 * 0.075 + 0.6 * 0.75)

"""Direct runner regression tests. No requests to a provider or real keyring."""
import json
import threading
from pathlib import Path

import pytest

from test_core import FAKE_CODEX, OPENAI, core, drop, job_text, make, run_until_idle, wait_for
from test_page import req, live  # noqa: F401
from sidecar import responses


def job(extra="", body="Review the supplied files."):
    return "---\nprovider: openai\ntitle: Check\n" + extra + "\n---\n" + body


def response(edits=None, report="Done.", complete=True):
    answer = {"complete": complete, "report": report, "edits": edits or []}
    return {"status": "completed", "output": [{"type": "message", "content": [
        {"type": "output_text", "text": json.dumps(answer)}]}],
        "usage": {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 400}, "output_tokens": 1000}}


def edit(path, before="", after="finished\n"):
    return {"path": path, "before": before, "after": after}


def stub(monkeypatch, answer):
    calls = []

    def send(self, body, key, timeout):
        assert key == OPENAI and 0 < timeout <= 3600
        calls.append(body)
        return answer

    monkeypatch.setattr(responses.Request, "send", send)
    return calls


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unmocked(*args, **kw):
        pytest.fail("Unexpected network call")
    monkeypatch.setattr(responses.Request, "send", unmocked)


def test_explicit_routing_and_defaults(tmp_path):
    (tmp_path / "sidecar.toml").write_text('default_provider="openai"\nopenai_model="gpt-5.4"\nopenai_effort="high"')
    cfg = core.load_config(tmp_path)
    j = core.parse_job("---\ntitle: X\n---\nRead", cfg=cfg)
    assert (j.provider, j.model, j.effort) == ("openai", "gpt-5.4", "high")
    assert core.parse_job(job_text(model="gpt-5.4-mini"), cfg=cfg).provider == "codex"
    assert core.parse_job(job("model: gpt-5.4-mini")).provider == "openai"
    for extra in ("model: gpt-5.3-codex", "effort: max", "resume: session", "inputs: ../elsewhere"):
        with pytest.raises(core.JobError):
            core.parse_job(job(extra))


def test_review_usage_retry_and_key_accounting(tmp_path, monkeypatch):
    calls = stub(monkeypatch, response())
    w = make(tmp_path, openai_key=OPENAI)
    w.set_provider("openai")
    w.set_key_cap("codex", 2)
    (tmp_path / "sample.md").write_text("Unique sample text.")
    (tmp_path / "other.md").write_text("Unlisted content.")
    drop(w, "review", job("inputs: sample.md"))
    run_until_idle(w)
    assert len(calls) == 1
    body = calls[0]
    assert body["store"] is False and body["text"]["format"]["strict"]
    assert "Unique sample text." in body["input"] and "Unlisted content." not in json.dumps(body)
    assert OPENAI not in json.dumps(body)
    info = w.job_info("review")
    assert info["meta"]["result"] == "pass" and info["meta"]["provider"] == "openai"
    assert info["tokens"]["cache_read"] == 400 and info["tokens"]["in"] == 1000
    assert w.spent == pytest.approx(.00498)
    assert w.key_room("openai") == w.key_room("codex") == 2 - .00498
    assert w.state["key_spent"]["claude"] == 0
    assert all(OPENAI.encode() not in f.read_bytes() and b"Unique sample text." not in f.read_bytes()
               for f in w.root.rglob("*") if f.is_file())
    w = make(tmp_path, cap=None, openai_key=OPENAI)
    assert w.default_provider == "openai" and w.key_room("openai") == pytest.approx(1.99502)
    w.retry("review")
    run_until_idle(w)
    assert len(calls) == 2 and calls[1]["input"] == body["input"]
    assert w.spent == pytest.approx(.00996)


def test_scoped_edit_and_creation(tmp_path, monkeypatch):
    w = make(tmp_path, openai_key=OPENAI)
    (tmp_path / "a.py").write_bytes(b"x = 1\r\n")
    stub(monkeypatch, response([edit("a.py", "x = 1", "x = 2"), edit("findings.md")]))
    drop(w, "review", job("outputs: a.py, findings.md"))
    run_until_idle(w)
    assert w.job_info("review")["meta"]["result"] == "pass"
    assert (tmp_path / "a.py").read_bytes() == b"x = 2\r\n"
    assert (tmp_path / "findings.md").read_text() == "finished\n"


@pytest.mark.parametrize("target", [".sidecar/state.json", ".git/config", ".env", "AGENTS.md", "private.txt",
                                   "locked/file.md", "keys.pem", "secrets.json", "contains-key.txt"])
def test_blocked_paths_not_sent(tmp_path, monkeypatch, target):
    cfg = core.Config(locked_paths=("/private.txt", "locked/**"))
    w = make(tmp_path, openai_key=OPENAI, cfg=cfg)
    (tmp_path / "contains-key.txt").write_text(OPENAI)
    calls = stub(monkeypatch, response())
    drop(w, "check", job("outputs: " + target))
    run_until_idle(w)
    assert not calls and w.job_info("check")["meta"]["result"] == "fail" and not w.spent


def test_reject_links(tmp_path):
    (tmp_path / "outside").write_text("private")
    try:
        (tmp_path / "link.md").symlink_to(tmp_path / "outside")
    except OSError:
        pytest.skip("No symlink support")
    with pytest.raises(responses.Failure):
        responses.path_for(tmp_path, "link.md", ())


@pytest.mark.parametrize("answer", [response([edit("other")]), response([edit("a.py", after="if:")]),
                                    response([edit("a.py", before="missing")]), response([]),
                                    response([edit("a.py")], complete=False),
                                    dict(response([edit("a.py")]), status="incomplete"),
                                    dict(response(), output=[])])
def test_bad_edits_do_not_write_but_count_tokens(tmp_path, monkeypatch, answer):
    w = make(tmp_path, openai_key=OPENAI)
    stub(monkeypatch, answer)
    drop(w, "check", job("outputs: a.py"))
    run_until_idle(w)
    assert w.job_info("check")["meta"]["result"] != "pass"
    assert not (tmp_path / "a.py").exists() and not (tmp_path / "other").exists()
    assert w.spent == pytest.approx(.00498)


def test_stale_edit(tmp_path, monkeypatch):
    w = make(tmp_path, openai_key=OPENAI)
    target = tmp_path / "readme.md"
    target.write_text("before")

    def send(*args):
        target.write_text("newer version")
        return response([edit("readme.md", "before", "after")])

    monkeypatch.setattr(responses.Request, "send", send)
    drop(w, "update", job("outputs: readme.md"))
    run_until_idle(w)
    assert target.read_text() == "newer version" and "changed" in w.job_info("update")["sections"]["Report"]


def test_shared_key_limit_and_independent_claude(tmp_path, monkeypatch):
    w = make(tmp_path, openai_key=OPENAI, codex_cmd=FAKE_CODEX, cfg=core.Config(lanes={"main": 4}))
    w.set_key_cap("openai", .01)
    w.set_parallel(4)
    pending = threading.Event()
    release = threading.Event()

    def send(self, body, key, timeout):
        pending.set()
        release.wait(5)
        return response()

    monkeypatch.setattr(responses.Request, "send", send)
    drop(w, "first", job())
    w.tick()
    try:
        assert pending.wait(3)
        drop(w, "second", job())
        drop(w, "cli", "---\ntitle: CLI\nprovider: codex\n---\nCheck")
        drop(w, "claude", job_text())
        w.tick()
        assert set(w.running) == {"first", "claude"}
        assert 0 < w.page_state()["providers"]["codex"]["reserved"] <= .01
    finally:
        release.set()
    wait_for(lambda: not w.running, w)
    assert len(w.page_state()["queued"]) == 2
    assert w.key_room("codex") == pytest.approx(.00502)
    w.set_key_cap("codex", 1)
    run_until_idle(w)
    assert w.state["key_spent"]["codex"] == pytest.approx(.00498 * 2 + .0093)


def test_cancel_stops_edit_and_preserves_late_usage(tmp_path, monkeypatch):
    w = make(tmp_path, openai_key=OPENAI)
    pending = threading.Event()

    def send(self, *args):
        pending.set()
        assert self.cancelled.wait(5)
        return response([edit("out.md")])

    monkeypatch.setattr(responses.Request, "send", send)
    drop(w, "direct", job("outputs: out.md"))
    w.tick()
    assert pending.wait(3) and w.stop_job("direct")
    run_until_idle(w)
    assert not (tmp_path / "out.md").exists() and w.spent == pytest.approx(.00498)
    assert w.job_info("direct")["meta"]["result"] == "stopped"


def test_missing_usage_blocks_writes(tmp_path, monkeypatch):
    w = make(tmp_path, openai_key=OPENAI)
    stub(monkeypatch, dict(response([edit("out.md")]), usage=None))
    drop(w, "x", job("outputs: out.md"))
    run_until_idle(w)
    assert not (tmp_path / "out.md").exists() and "uncounted" in w.job_info("x")["meta"]["cost_usd"]


def test_one_openai_key_and_cap_in_both_routes(live):
    app, vault, _ = live
    for name, data in [("provider", {"provider":"openai"}), ("setup/key", {"provider":"codex", "key":OPENAI}),
                       ("key_cap", {"provider":"openai", "cap":3}), ("cap", {"cap":10})]:
        assert req(app, "POST", "/api/" + name, data)[0] == 200
    assert app.state()["default_provider"] == "openai" and app.state()["providers"]["codex"]["cap"] == 3
    assert app.w.key_for("openai") == vault.for_provider("codex").get() == OPENAI
    assert req(app, "POST", "/api/forget", {"provider": "openai"})[0] == 200
    assert not app.w.has_key()

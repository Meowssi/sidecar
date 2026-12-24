"""Direct runner regression tests. No requests to a provider or real keyring."""
import json
import threading

import pytest

from test_core import FAKE_CODEX, OPENAI, core, drop, job_text, make, run_until_idle, wait_for
from test_page import req, live  # noqa: F401
from sidecar import responses

SEND = responses.Request.send


def job(extra="", body="Review the supplied files."):
    model = "" if "model:" in extra else "model: gpt-5.4-mini\n"
    return "---\nprovider: openai\ntitle: Check\n" + model + extra + "\n---\n" + body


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
    tokens = core.replay_log(w.log_path("review")).tokens()
    assert tokens["cache_read"] == 400 and tokens["in"] == 1000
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
        drop(w, "cli", "---\ntitle: CLI\nprovider: codex\nmodel: gpt-5.4-mini\n---\nCheck")
        drop(w, "claude", job_text())
        w.tick()
        assert set(w.running) == {"first", "claude"}
        assert 0 < w.page_state()["providers"]["codex"]["reserved"] <= .01
    finally:
        release.set()
    wait_for(lambda: not w.running, w)
    assert len(w.page_state()["queued"]) == 2
    assert w.key_room("codex") == pytest.approx(.00502)
    w.set_key_cap("codex", 2)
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
    w.set_key_cap("codex", .05)
    stub(monkeypatch, dict(response([edit("out.md")]), usage=None))
    drop(w, "x", job("outputs: out.md"))
    run_until_idle(w)
    assert not (tmp_path / "out.md").exists() and "uncounted" in w.job_info("x")["meta"]["cost_usd"]
    assert 0.049 < w.reserved() <= .05 and w.reserved("claude") == w.spent == 0
    w = make(tmp_path, cap=None, openai_key=OPENAI)
    assert w.budget_wait(core.parse_job(job())) and w.page_state()["unconfirmed"] > 0
    assert not w.budget_wait(core.parse_job(job_text()))
    with pytest.raises(ValueError, match="missing OpenAI usage"):
        w.start_fresh()
    w.start_fresh(w.state["unconfirmed"])
    assert not w.reserved() and w.key_room("openai") == .05


@pytest.mark.parametrize("path", ["locked.txt", "sub/locked.txt", "lib/private/x", "lib/sub/private/x"])
def test_recursive_locks_include_zero_directories(tmp_path, path):
    with pytest.raises(responses.Failure, match="protected"):
        responses.path_for(tmp_path, path, ("/**/locked.txt", "/lib/**/private/**"))


@pytest.mark.parametrize("note", [True, False])
def test_interrupted_retry_keeps_direct_scope(tmp_path, note):
    w = make(tmp_path, openai_key=OPENAI)
    text = job("inputs: a.txt\noutputs: b.txt\ntimeout_min: 3")
    (w.dirs["running"] / "task.md").write_text(text)
    if note:
        w._save_run("run-1", core.parse_job(text, "task"), "", "Check", .04)
    w = make(tmp_path, cap=None, openai_key=OPENAI)
    assert w.reserved() == (.04 if note else 0)
    w.retry("task")
    retry = core.parse_job((w.dirs["queue"] / "task.md").read_text())
    assert retry.provider == "openai" and retry.timeout_min == 3
    assert retry.inputs == ("a.txt",) and retry.outputs == ("b.txt",)


def test_parallel_direct_jobs_share_room_and_serialize_overlaps(tmp_path, monkeypatch):
    w = make(tmp_path, openai_key=OPENAI, cfg=core.Config(lanes={"main": 4}))
    w.set_parallel(4)
    w.set_key_cap("openai", .12)
    pending = [threading.Event(), threading.Event()]
    limits = []
    release = threading.Event()

    def send(self, body, *args):
        limits.append(body["max_output_tokens"])
        pending[len(limits) - 1].set()
        release.wait(5)
        return response([edit(path) for path in json.loads(body["input"])["outputs"]])

    monkeypatch.setattr(responses.Request, "send", send)
    drop(w, "first", job("outputs: report.md"))
    w.tick()
    try:
        assert pending[0].wait(3)
        drop(w, "overlap", job("inputs: report.md"))
        drop(w, "other", job("outputs: other.md"))
        w.tick()
        assert pending[1].wait(3)
        assert set(w.running) == {"first", "other"}
        assert 0 < limits[1] < limits[0] and 0 < w.reserved() <= .12
        assert "same files" in w.page_state()["queued"][0]["budget_wait"]
    finally:
        release.set()
    w.paused = True
    wait_for(lambda: not w.running, w)
    assert w.spent == pytest.approx(.00996) and not w.reserved()
    assert not w.budget_wait(core.parse_job(job("inputs: report.md")))


@pytest.mark.parametrize("status", [401, 307, 500])
def test_fixed_transport_and_shared_key_refusal(tmp_path, monkeypatch, status):
    calls = []

    class Connection:
        def __init__(self, host, timeout):
            assert host == "api.openai.com" and timeout <= 90
            self.status = status

        def connect(self):
            pass

        def request(self, method, path, body, headers):
            assert (method, path) == ("POST", "/v1/responses")
            assert headers["Authorization"] == "Bearer " + OPENAI and OPENAI.encode() not in body
            calls.append(path)

        def getresponse(self):
            return self

        def close(self):
            pass

    monkeypatch.setattr(responses.http.client, "HTTPSConnection", Connection)
    monkeypatch.setattr(responses.Request, "send", SEND)
    w = make(tmp_path, openai_key=OPENAI)
    drop(w, "direct", job())
    run_until_idle(w)
    assert calls == ["/v1/responses"]
    assert bool(w.reserved()) == (status == 500)
    for runner in ("codex", "openai"):
        assert bool(w.provider_block(runner)) == (status == 401)
    assert not w.provider_block("claude")


def test_one_openai_key_and_cap_in_both_routes(live):
    app, vault, _ = live
    for name, data in [("provider", {"provider":"openai"}), ("setup/key", {"provider":"codex", "key":OPENAI}),
                       ("key_cap", {"provider":"openai", "cap":3})]:
        assert req(app, "POST", "/api/" + name, data)[0] == 200
    assert app.state()["default_provider"] == "openai" and app.state()["providers"]["codex"]["cap"] == 3
    assert app.w.key_for("openai") == vault.for_provider("codex").get() == OPENAI
    assert req(app, "POST", "/api/forget", {"provider": "openai"})[0] == 200
    assert not app.w.has_key()


def test_overlapping_match_is_ambiguous():
    with pytest.raises(responses.Failure):
        responses.checked_edits({"a.md": "aaa"}, ("a.md",), [{"path": "a.md", "before": "aa", "after": "b"}], str)


def test_other_drive_is_refused_before_the_paid_request(tmp_path, monkeypatch):
    calls = stub(monkeypatch, response())
    monkeypatch.setattr(responses, "_drive", lambda p: str(p))
    w = make(tmp_path, openai_key=OPENAI)
    drop(w, "x", job("outputs: new.md"))
    run_until_idle(w)
    assert not calls and "same drive" in w.job_info("x")["sections"]["Report"] and not w.spent


def test_cache_writes_are_counted_and_reserved():
    u = {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 400, "cache_write_tokens": 500}, "output_tokens": 0}
    st = core.StreamState()
    st.feed({"type": "result", "modelUsage": responses.usage({"usage": u}, "gpt-6.2-sol")}, 0.0)
    assert st.job_cost()[0] == pytest.approx((100 * 2 + 400 * .1 + 500 * 2.5) / 1e6)
    del u["input_tokens_details"]["cache_write_tokens"]  # not reported: the dearer rate on newer models only
    for model, wrote in (("gpt-6.2-sol", 600), ("gpt-5.4", 0)):
        assert responses.usage({"usage": u}, model)[model]["cacheCreationEphemeral5mInputTokens"] == wrote
    for bad in (700, False, [], "", None):
        u["input_tokens_details"]["cache_write_tokens"] = bad
        with pytest.raises(responses.Failure):
            responses.usage({"usage": u}, "gpt-6.2-sol")
    body, bound = responses.payload(core.parse_job(job("model: gpt-6.2-sol")), {}, "", core.PRICES["gpt-6.2-sol"], 5, lambda t: t)
    size = len(json.dumps({k: v for k, v in body.items() if k != "max_output_tokens"}, ensure_ascii=False).encode())
    assert bound >= (size * 2.5 + body["max_output_tokens"] * 10) / 1e6


@pytest.mark.parametrize("cap, size", [(.71, 0), (1.9, 120_000)])
def test_a_direct_job_waits_while_a_reservation_leaves_too_little(tmp_path, monkeypatch, cap, size):
    w = make(tmp_path, openai_key=OPENAI, cfg=core.Config(lanes={"main": 4}))
    release, sent = threading.Event(), threading.Event()

    def send(self, *args):
        sent.set()
        release.wait(5)
        return response()

    monkeypatch.setattr(responses.Request, "send", send)
    w.set_key_cap("openai", cap)
    (tmp_path / "big.txt").write_text("x" * size)
    big = "model: gpt-6.3-astra\ninputs: big.txt\n"
    reads = []
    read = responses.read_files
    monkeypatch.setattr(responses, "read_files", lambda run, *args: reads.append(run.job.id) or read(run, *args))
    drop(w, "a", job("model: gpt-6.3-astra"))
    w.tick()
    try:
        assert sent.wait(3)
        assert (w._room("openai") > 1) == bool(size)
        drop(w, "b", job(big))
        wait_for(lambda: "b" in w._no_room, w)
        for _ in range(3):
            w.tick()
        assert reads.count("b") == 1  # not read again on every tick
        assert set(w.running) == {"a"} and "reserved" in w.page_state()["queued"][0]["budget_wait"]
    finally:
        release.set()
    run_until_idle(w)
    assert w.job_info("b")["meta"]["result"] == "pass"


def test_unaffordable_direct_jobs_stay_queued_and_do_not_block_others(tmp_path, monkeypatch):
    w = make(tmp_path, openai_key=OPENAI, cfg=core.Config(lanes={"main": 4}))
    monkeypatch.setattr(responses.Request, "send", lambda *args: response())
    big = "model: gpt-6.3-astra"
    drop(w, "a", job(big))
    run_until_idle(w)
    log = w.log_path("a").read_text()
    brief = w.original_brief("a")
    drop(w, "a", job(big) + "\nAnother brief")
    w.set_key_cap("openai", .07)
    drop(w, "b", job(big))
    drop(w, "c", job("model: gpt-6-luna"))
    wait_for(lambda: w.report_path("c") and not w.running and len(w._no_room) == 2, w)
    w.tick()
    s = w.page_state()
    assert not w.running and [q["id"] for q in s["queued"]] == ["a", "b"]
    assert all("Raise the cap" in q["budget_wait"] for q in s["queued"])
    assert w.job_info("a")["meta"]["result"] == "pass" and w.log_path("a").read_text().startswith(log)
    assert w.original_brief("a") == brief
    assert not list(w.dirs["running"].iterdir()) and not list(w.dirs["history"].iterdir())
    w.set_key_cap("openai", 5)
    run_until_idle(w)
    assert all(w.job_info(name)["meta"]["result"] == "pass" for name in "abc")


@pytest.mark.parametrize("blocked", ["queue", "running", "taken"])
def test_a_job_that_cannot_go_back_to_the_queue_fails_and_keeps_its_old_report_archived(tmp_path, monkeypatch, blocked):
    w = make(tmp_path, openai_key=OPENAI)
    monkeypatch.setattr(responses.Request, "send", lambda *args: response())
    drop(w, "a", job("model: gpt-6.3-astra"))
    run_until_idle(w)
    w.retry("a")
    w.set_key_cap("openai", .07)
    own = w._own_folder
    w.tick()
    monkeypatch.setattr(w, "_own_folder", lambda name: name != blocked and own(name))  # a link now
    w.paused = True
    if blocked == "taken":
        drop(w, "a", job("model: gpt-6-luna"))  # a newer job with this id is waiting
    wait_for(lambda: not w.running, w)
    assert w.job_info("a")["meta"]["result"] == "fail" and not list(w.dirs["done"].iterdir())
    assert len(list(w.dirs["history"].iterdir())) == 1 and len(list(w.dirs["queue"].iterdir())) == (blocked == "taken")


def test_a_report_without_a_saved_brief_gets_its_own_brief_back(tmp_path, monkeypatch):
    w = make(tmp_path, openai_key=OPENAI)
    monkeypatch.setattr(responses.Request, "send", lambda *args: response())
    drop(w, "a", job("model: gpt-6.3-astra"))
    run_until_idle(w)
    w._brief_path("a").unlink()
    brief = w.original_brief("a")
    w.set_key_cap("openai", .07)
    drop(w, "a", job("model: gpt-6.3-astra") + "\nOther work")
    wait_for(lambda: "a" in w._no_room, w)
    assert brief and w.original_brief("a") == brief

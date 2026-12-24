"""Tests for the local page server: Host / token / Origin guards, the key never leaving the
server, one Sidecar per folder and a lock left behind by a dead Sidecar. Fake program, in-memory
keyring under the service name "sidecar-test"; no real key and no real keyring entry."""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sidecar import core, server  # noqa: E402

FAKE = [sys.executable, str(ROOT / "sidecar" / "fake_claude.py")]
KEY = "sk-ant-api03-PAGETESTKEY-9876543210zyxw"


class FakeKeyring:
    def __init__(self):
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service, user):
        return self.store.get((service, user))

    def set_password(self, service, user, value):
        self.store[(service, user)] = value

    def delete_password(self, service, user):
        del self.store[(service, user)]


def test_vault():
    return core.KeyVault(service="sidecar-test", backend=FakeKeyring())


@pytest.fixture
def live(tmp_path):
    ready, apps = threading.Event(), []
    vault = test_vault()
    t = threading.Thread(
        target=server.serve,
        kwargs=dict(project=tmp_path, port=0, vault=vault, claude_cmd=FAKE, cfg=core.Config(), open_browser=False, ready=ready, app_out=apps),
        daemon=True,
    )
    t.start()
    assert ready.wait(10)
    app = apps[0]
    yield app, vault, tmp_path
    app.quit.set()
    t.join(10)


def req(app, method, path, body=None, host=None, token=True, origin=True, ctype="application/json"):
    c = http.client.HTTPConnection("127.0.0.1", app.port, timeout=5)
    h = {"Host": host or f"127.0.0.1:{app.port}"}
    if token:
        h[server.TOKEN_HEADER] = app.token if token is True else token
    if origin is True and method == "POST":
        h["Origin"] = f"http://{h['Host']}"
    elif isinstance(origin, str):
        h["Origin"] = origin
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = ctype
    c.request(method, path, body=data, headers=h)
    r = c.getresponse()
    return r.status, dict(r.getheaders()), r.read()


test_vault.__test__ = False  # a helper, not a test


def test_server_rejects_wrong_host_token_and_origin(live):
    app, _, _ = live
    assert req(app, "GET", "/api/state", host="evil.example:80")[0] == 403
    assert req(app, "GET", "/", host="evil.example")[0] == 403
    assert req(app, "GET", "/api/state", token=False)[0] == 403
    assert req(app, "POST", "/api/pause", {}, origin=False)[0] == 403
    assert req(app, "POST", "/api/pause", {}, origin="http://evil.example")[0] == 403
    assert req(app, "POST", "/api/pause", {}, token=False)[0] == 403
    assert req(app, "POST", "/api/pause", {}, ctype="text/plain")[0] == 415
    assert req(app, "POST", "/api/no_such_action", {})[0] == 404
    st, hdrs, _ = req(app, "OPTIONS", "/api/pause")
    assert st == 405 and not any(k.lower().startswith("access-control") for k in hdrs)
    st, hdrs, _ = req(app, "GET", "/api/state")
    assert st == 200 and not any(k.lower().startswith("access-control") for k in hdrs)


def test_page_carries_token_and_csp(live):
    app, _, _ = live
    st, hdrs, body = req(app, "GET", "/", token=False)
    assert st == 200
    assert app.token.encode() in body and b"__NONCE__" not in body and b"__SIDECAR_TOKEN__" not in body
    csp = hdrs["Content-Security-Policy"]
    assert "script-src 'nonce-" in csp and "frame-ancestors 'none'" in csp
    assert b"innerHTML" not in body  # job text is only ever set as text


def test_ping_holds_nothing_private(live):
    app, _, _ = live
    st, _, body = req(app, "GET", "/api/ping", token=False)
    assert st == 200 and json.loads(body) == {"sidecar": True}


def test_setup_never_sends_the_key_back_and_start_needs_cap(live):
    app, vault, _ = live
    assert req(app, "POST", "/api/start", {})[0] == 400
    assert req(app, "POST", "/api/setup/key", {"key": KEY})[0] == 200
    assert vault.get() == KEY
    assert req(app, "POST", "/api/key_cap", {"provider": "claude", "cap": 25})[0] == 200
    assert req(app, "POST", "/api/start", {})[0] == 200
    _, _, body = req(app, "GET", "/api/state")
    s = json.loads(body)
    assert KEY.encode() not in body and s["key_saved"] is True and s["cap"] == 25 and s["started"] is True
    assert req(app, "POST", "/api/key_cap", {"provider": "claude", "cap": "lots"})[0] == 400
    for f in app.w.root.rglob("*"):
        if f.is_file() and f.name != "sidecar.lock":  # held open by the running server; holds no text
            assert KEY not in f.read_text(encoding="utf-8", errors="replace"), f


def test_key_cap_controls_are_independent_and_validate(live):
    app, _, _ = live

    def change(body):
        return req(app, "POST", "/api/key_cap", body)[0]

    assert change({"provider": "codex", "cap": 2.75}) == 200
    assert change({"provider": "claude", "cap": 5}) == 200
    for bad in (0, -1, True, "2", 0.001, 1000001, [], float("inf"), float("nan")):
        assert change({"provider": "codex", "cap": bad}) == 400
    assert change({"provider": "codex"}) == 400
    assert change({"provider": "unknown", "cap": None}) == 400
    assert app.state()["providers"]["codex"]["cap"] == 2.75
    assert change({"provider": "codex", "cap": None}) == 200
    assert app.state()["providers"]["codex"]["cap"] is None
    assert app.state()["providers"]["claude"]["cap"] == 5
    assert app.state()["cap"] == 5


def test_state_carries_the_setup_message_and_sidecar_writes_nothing_outside_its_folder(live):
    app, _, tmp_path = live
    _, _, body = req(app, "GET", "/api/state")
    text = json.loads(body)["setup_prompt"]
    assert f"http://127.0.0.1:{app.port}" in text and str(app.w.dirs["queue"]) in text
    assert (app.w.root / "README-for-claude.md").is_file()
    assert sorted(p.name for p in tmp_path.iterdir()) == [core.STATE_DIR_NAME]  # no CLAUDE.md or anything else


def test_planner_action_is_gone(live):
    app, _, _ = live
    assert req(app, "POST", "/api/give_work", {"text": "Tidy the README"})[0] == 404
    _, _, body = req(app, "GET", "/", token=False)
    assert b"Get set up" in body and b"btnGive" not in body


def test_jobs_at_once_action_validates_and_shows_in_state(live):
    app, _, _ = live
    assert json.loads(req(app, "GET", "/api/state")[2])["parallel"] == 3
    assert req(app, "POST", "/api/parallel", {"parallel": 5})[0] == 200
    for bad in (0, 11, "lots", None, 2.5):
        assert req(app, "POST", "/api/parallel", {"parallel": bad})[0] == 400
    assert json.loads(req(app, "GET", "/api/state")[2])["parallel"] == 5


def test_second_start_opens_the_running_one(live):
    app, _, tmp_path = live
    rc = server.serve(project=tmp_path, port=0, vault=test_vault(), claude_cmd=FAKE, cfg=core.Config(), open_browser=False)
    assert rc == 0  # found the running Sidecar; did not start another
    assert server.InstanceLock(tmp_path / core.STATE_DIR_NAME).running_port() == app.port


def test_launcher_waits_for_project_without_opening_folder_or_keys(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    calls = []
    vault = test_vault()
    monkeypatch.setattr(vault._backend, "get_password", lambda *args: calls.append(True))
    monkeypatch.setattr(core, "KeyVault", lambda: vault)
    monkeypatch.setattr(server, "serve", lambda **kwargs: kwargs["project"])
    assert core.main(["--no-browser"]) is None
    assert core.main(["--project", str(tmp_path)]) == tmp_path
    app = server.App(vault, 12345, FAKE, None, core.DEFAULT_PERMISSION_MODE)
    assert not app.state()["project"] and not app.state()["setup_prompt"]
    with pytest.raises(ValueError, match="Choose a project"):
        app.act("start", {})
    monkeypatch.setattr(server, "browse_folder", lambda: str(tmp_path))
    assert app.act("browse", {}) == {"path": str(tmp_path)}
    assert not calls and not list(tmp_path.iterdir())


def test_same_port_relaunch_preserves_project(live, monkeypatch):
    app, _, folder = live
    other = folder / "other"
    other.mkdir()
    opened = []
    monkeypatch.setattr(server.webbrowser, "open", opened.append)
    before = app.token
    for requested in (None, other, folder):
        assert server.serve(project=requested, port=app.port, vault=test_vault(), claude_cmd=FAKE) == 0
    assert opened == [f"http://127.0.0.1:{app.port}/#relaunch"] * 3
    assert app.token == before and app.w.repo == folder
    assert not list(other.iterdir())


def test_switch_isolates_projects_and_revokes_old_pages(live):
    app, _, first = live
    second = first / "second project"
    second.mkdir()
    (second / "sidecar.toml").write_text('default_provider = "codex"\n')
    app.act("setup/key", {"key": KEY})
    app.act("key_cap", {"provider": "claude", "cap": 8})
    app.act("start", {})
    app.act("pause", {})
    core.atomic_write(app.w.dirs["queue"] / "one.md", "---\ntitle: One\n---\nTest")
    old = app.token
    assert req(app, "POST", "/api/project", {"path": str(second)})[0] == 200
    state = app.state()
    assert state["project"] == str(second) and str(second / core.STATE_DIR_NAME / "queue") in state["setup_prompt"]
    assert not state["started"] and not state["queued"] and state["cap"] is None
    assert state["default_provider"] == "codex"
    assert req(app, "GET", "/api/state", token=old)[0] == 403
    assert req(app, "POST", "/api/key_cap", {"provider": "claude", "cap": 50}, token=old)[0] == 403
    app.act("key_cap", {"provider": "claude", "cap": 3})
    assert req(app, "POST", "/api/start", {}, token=old)[0] == 403
    assert not app.state()["started"]
    app.act("project", {"path": str(first)})
    state = app.state()
    assert not state["started"] and state["cap"] == 8
    assert [j["id"] for j in state["queued"]] == ["one"]
    assert app.token != old


def test_bad_or_busy_project_preserves_active_dashboard(live):
    app, _, first = live
    other = first / "other"
    other.mkdir()
    before = app.token
    for path in (None, [], "", ".", str(first / "absent"), str(app.w.root), "bad\x00path"):
        assert req(app, "POST", "/api/project", {"path": path})[0] == 400
    lock = server.InstanceLock(other / core.STATE_DIR_NAME)
    assert lock.acquire()
    try:
        assert req(app, "POST", "/api/project", {"path": str(other)})[0] == 400
    finally:
        lock.release()
    (other / "sidecar.toml").write_text("broken = true")
    assert req(app, "POST", "/api/project", {"path": str(other)})[0] == 400
    assert lock.acquire()
    lock.release()
    assert app.w.repo == first and app.token == before


def link_folder(link, target):
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as e:
        pytest.skip(f"Directory links unavailable: {e}")


def test_switch_rejects_another_projects_queue(live):
    app, _, first = live
    second = first / "second"
    root = second / core.STATE_DIR_NAME
    root.mkdir(parents=True)
    link_folder(root / "queue", app.w.dirs["queue"])
    old = app.token
    status, _, data = req(app, "POST", "/api/project", {"path": str(second)})
    assert status == 400 and "queue" in json.loads(data)["error"]
    assert app.token == old and app.w.repo == first


def test_queue_replaced_after_selection_blocks_start_and_setup(live):
    app, _, first = live
    other = first / "other"
    other.mkdir()
    foreign = other / "job.md"
    foreign.write_text("---\ntitle: Other project\n---\nDo it.")
    app.act("setup/key", {"key": KEY})
    app.act("key_cap", {"provider": "claude", "cap": 5})
    with app.lock:
        queue = app.w.dirs["queue"]
        queue.rmdir()
        link_folder(queue, other)
        app.w.started = True
        app.w.tick()
        assert not app.w.running and foreign.exists()
    state = app.state()
    assert not state["queued"] and not state["setup_prompt"] and state["alert"]
    assert req(app, "POST", "/api/start", {})[0] == 400


def test_switch_does_not_interrupt_in_flight_job(live):
    app, _, first = live
    other = first / "other"
    other.mkdir()
    with app.lock:
        app.act("setup/key", {"key": KEY})
        app.act("key_cap", {"provider": "claude", "cap": 10})
        core.atomic_write(app.w.dirs["queue"] / "job.md", "---\ntitle: Busy\n---\nFAKE steps=2 sleep=8")
        app.act("start", {})
        app.w.tick()
        app.act("pause", {})
    status, _, data = req(app, "POST", "/api/project", {"path": str(other)})
    assert status == 400 and "running jobs" in json.loads(data)["error"]
    assert app.w.repo == first and not app.w.running["job"].killed
    assert not list(other.iterdir())


def test_instance_lock_is_exclusive(tmp_path):
    a, b = server.InstanceLock(tmp_path), server.InstanceLock(tmp_path)
    assert a.acquire()
    assert not b.acquire()
    a.release()
    assert b.acquire()
    b.release()


def test_lock_left_by_a_dead_sidecar_does_not_block_the_next_start(tmp_path):
    """A Sidecar that dies without releasing leaves sidecar.lock and sidecar.instance.json behind;
    the OS frees the lock, so the next start gets it."""
    code = textwrap.dedent(
        f"""
        import os, sys
        sys.path.insert(0, {str(ROOT)!r})
        from sidecar import server
        lock = server.InstanceLock({str(tmp_path)!r})
        assert lock.acquire()
        lock.write_info(54321)
        os._exit(0)
        """
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "sidecar.lock").exists() and (tmp_path / "sidecar.instance.json").exists()
    lock = server.InstanceLock(tmp_path)
    assert lock.acquire()
    lock.release()


def test_provider_key_isolation_and_settings(live):
    app, vault, _ = live
    openai = "sk-fake-openai-99999"
    assert req(app, "POST", "/api/setup/key", {"provider": "codex", "key": openai})[0] == 200
    assert vault.get() is None and vault.for_provider("codex").get() == openai
    assert req(app, "POST", "/api/key_cap", {"provider": "codex", "cap": 5})[0] == 200
    assert req(app, "POST", "/api/start", {})[0] == 200
    assert app.state()["default_provider"] == "codex"
    assert req(app, "POST", "/api/setup/key", {"key": KEY})[0] == 200
    assert req(app, "POST", "/api/provider", {"provider": "claude"})[0] == 200
    assert req(app, "POST", "/api/setup/key", {"provider": "codex", "key": KEY})[0] == 400
    for action in ("setup/key", "forget", "provider"):
        for bad in ("unknown", None, []):
            assert req(app, "POST", "/api/" + action, {"provider": bad, "key": KEY})[0] == 400
    body = req(app, "GET", "/api/state")[2]
    assert openai.encode() not in body and KEY.encode() not in body
    assert all(p["saved"] for p in json.loads(body)["providers"].values())
    assert req(app, "POST", "/api/forget", {"provider": "codex"})[0] == 200
    assert vault.get() == KEY and vault.for_provider("codex").get() is None
    assert app.state()["started"] and app.state()["default_provider"] == "claude"


def test_session_actions_validate_and_keep_provider(live):
    app, _, _ = live
    meta = "---\nid: x\nprovider: codex\nmodel: gpt-5.4-mini\neffort: high\nlane: main\ntitle: Job\ntimeout_min: 7\noutputs: docs/test.md\nsession_id: thread1\n---\n"
    core.atomic_write(app.w.dirs["done"] / "x.md", meta + "\n## Brief\n\nOriginal task\n")
    for action in ("continue", "retry"):
        for bad in ("../x", None, [], "missing"):
            assert req(app, "POST", "/api/" + action, {"id": bad, "message": "go"})[0] == 400
    for message in ("", None, 9, "x" * 20001):
        assert req(app, "POST", "/api/continue", {"id": "x", "message": message})[0] == 400
    assert req(app, "POST", "/api/continue", {"id": "x", "message": "More"})[0] == 200
    queued = app.w.dirs["queue"] / "x.md"
    job = core.parse_job(queued.read_text())
    assert job.resume == "thread1" and job.body.strip() == "More" and job.provider == "codex"
    assert req(app, "POST", "/api/retry", {"id": "x"})[0] == 400
    queued.unlink()
    assert req(app, "POST", "/api/retry", {"id": "x"})[0] == 200
    job = core.parse_job(queued.read_text())
    assert not job.resume and job.body.strip() == "Original task" and job.provider == "codex"
    assert job.timeout_min == 7 and job.outputs == ("docs/test.md",)


def test_unexpected_errors_and_odd_tokens_get_an_answer(live, monkeypatch):
    app, _, _ = live
    assert req(app, "GET", "/api/state", token="\xe9")[0] == 403

    def broken(*args):
        raise PermissionError("in use")

    monkeypatch.setattr(app.w, "usage", broken)
    status, _, body = req(app, "GET", "/api/usage")
    assert status == 500 and "PermissionError" in json.loads(body)["error"]
    monkeypatch.setattr(app.w, "set_parallel", broken)
    assert req(app, "POST", "/api/parallel", {"parallel": 2})[0] == 500


def test_start_launches_waiting_jobs_at_once(live):
    app, _, _ = live
    app.act("setup/key", {"key": KEY})
    app.act("key_cap", {"provider": "claude", "cap": 5})
    core.atomic_write(app.w.dirs["queue"] / "j.md", "---\ntitle: Now\n---\nFAKE sleep=5")
    with app.lock:
        app.act("start", {})
        assert "j" in app.w.running


def test_start_fresh_action_and_the_old_total_is_gone(live):
    app, _, _ = live
    app.act("key_cap", {"provider": "claude", "cap": 5})
    core.atomic_write(app.w.dirs["done"] / "j.md", "---\ntitle: Old\nresult: pass\n---\n")
    assert len(app.state()["jobs"]) == 1
    for bad in ("x", None, -1, True, []):
        assert req(app, "POST", "/api/fresh", {"unconfirmed": bad})[0] == 400
    code, _, body = req(app, "POST", "/api/fresh", {})
    assert code == 200 and "1 finished job moved" in json.loads(body)["message"]
    assert not app.state()["jobs"] and app.state()["cap"] == 5
    assert req(app, "POST", "/api/cap", {"cap": 5})[0] == 404


def test_nothing_starts_once_quit_was_clicked(live):
    app, _, _ = live
    app.act("setup/key", {"key": KEY})
    app.act("key_cap", {"provider": "claude", "cap": 5})
    core.atomic_write(app.w.dirs["queue"] / "j.md", "---\ntitle: Late\n---\nx")
    with app.lock:
        app.act("quit", {})
        with pytest.raises(ValueError, match="closing"):
            app.act("start", {})
        assert not app.w.running


def test_handover_is_read_again_when_the_job_changes_meanwhile(live, monkeypatch):
    app, _, _ = live
    path = app.w.dirs["done"] / "j.md"
    core.atomic_write(path, "---\ntitle: Old\nresult: pass\n---\n")
    handover, calls = app.w.handover, []

    def slow(job_id):
        calls.append(job_id)
        text = handover(job_id)
        if len(calls) < 3:
            core.atomic_write(path, "---\ntitle: New run" + "!" * len(calls) + "\nresult: pass\n---\n")
            os.utime(path, (len(calls), len(calls)))
        if len(calls) == 2:
            raise FileNotFoundError("moved to history")
        return text

    monkeypatch.setattr(app.w, "handover", slow)
    code, _, body = req(app, "GET", "/api/handover?id=j")
    assert code == 200 and len(calls) == 3 and "New run!!" in json.loads(body)["text"]
    assert req(app, "GET", "/api/handover?id=none")[0] == 400

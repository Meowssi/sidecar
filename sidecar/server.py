"""Sidecar's web page: a small local server (Python standard library only).

Listens on 127.0.0.1 only. Every request must carry a Host header naming this server
(stops DNS-rebinding pages). Every /api call needs the per-run token the page is served
with; every POST also needs a same-origin Origin header and a JSON body. No CORS headers
are sent, so other sites cannot read anything. The API key goes into the server, never
out of it: no response holds it, and the page shows only whether one is saved. The page
loads nothing from the internet.

One Sidecar per project folder: a lock file in <project>/.sidecar. A second start finds the
running one's port in sidecar.instance.json, opens its page and exits.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import core as W

HERE = Path(__file__).resolve().parent
PAGE = HERE / "page.html"
MAX_BODY = 64 * 1024
TOKEN_HEADER = "X-Sidecar-Token"

# Explicit allowlist for dashboard actions. Browsing only returns a path for confirmation.
ACTIONS = ("project", "browse", "setup/key", "forget", "provider", "cap", "key_cap", "parallel",
           "start", "pause", "quit", "stop_job", "continue", "retry")


class LocalServer(ThreadingHTTPServer):
    allow_reuse_address = False  # on Windows reuse would let two servers share a port
    daemon_threads = True


class InstanceLock:
    """An OS file lock on <root>/sidecar.lock, held while Sidecar runs. Freed by the OS if Sidecar dies,
    so a stale lock file left by a crash never blocks the next start."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.path = self.root / "sidecar.lock"
        self.info = self.root / "sidecar.instance.json"
        self.fh = None

    def acquire(self) -> bool:
        self.root.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self.fh = fh
        return True

    def write_info(self, port: int) -> None:
        W.atomic_write(self.info, json.dumps({"pid": os.getpid(), "port": port}))

    def running_port(self) -> int | None:
        try:
            port = json.loads(self.info.read_text(encoding="utf-8")).get("port")
            return int(port) if isinstance(port, int) and 0 < port < 65536 else None
        except (OSError, ValueError, AttributeError):
            return None

    def release(self) -> None:
        if self.fh:
            try:
                self.info.unlink(missing_ok=True)
                if os.name == "nt":
                    import msvcrt

                    self.fh.seek(0)
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            self.fh.close()
            self.fh = None


class AlreadyRunning(ValueError):
    def __init__(self, port: int):
        self.port = port
        super().__init__(f"That project is open at http://127.0.0.1:{port}/. Use its dashboard or quit it first.")


def browse_folder() -> str:
    # Tk must run on a main thread. The dialog must never block the scheduler.
    script = """
import json, tkinter as tk
from tkinter import filedialog
root = tk.Tk()
root.withdraw()
root.attributes("-topmost", True)
print(json.dumps(filedialog.askdirectory(parent=root, title="Choose Sidecar project", mustexist=True)))
root.destroy()
"""
    try:
        result = subprocess.run([sys.executable, "-I", "-c", script], capture_output=True, check=True)
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise ValueError("Folder browser unavailable. Paste the full project path instead.") from None


class App:
    """One dashboard and at most one selected project. The lock outlives project changes."""

    def __init__(self, vault, port: int, claude_cmd: list[str], codex_cmd: list[str] | None, permission_mode: str):
        self.w: W.Sidecar | None = None
        self.instance: InstanceLock | None = None
        self.claude_cmd = claude_cmd
        self.codex_cmd = codex_cmd
        self.permission_mode = permission_mode
        self.vault = vault
        self.port = port
        self.token = secrets.token_urlsafe(32)
        self.quit = threading.Event()
        self.lock = threading.RLock()
        self.browsing = threading.Lock()

    def select_project(self, project: Path, root: Path | None = None, cfg: W.Config | None = None) -> None:
        """Called at startup or under self.lock. Keep the old project until the new one is ready."""
        # Refuse before any filesystem access so a slow target cannot stall a running job's cap checks.
        if self.w and self.w.running:
            raise ValueError("Pause and wait for running jobs to finish before switching projects.")
        if self.quit.is_set():
            raise ValueError("Sidecar is closing.")
        if not project.is_absolute() or not project.is_dir():
            raise ValueError("Enter the full path to an existing project folder.")
        project = project.resolve()
        if W.STATE_DIR_NAME in (part.lower() for part in project.parts):
            raise ValueError("Choose the project folder that contains .sidecar.")
        if self.w and project == self.w.repo:
            return
        root = root or project / W.STATE_DIR_NAME
        if root.resolve() != root:
            raise ValueError("The project state folder must be inside the project, without a link.")
        # Check before acquiring the lock or recovering interrupted jobs. A linked
        # queue, for example, would run another project's jobs under this project's cap.
        for name in (*W.STATE_SUBDIRS, "codex", "state.json", "ledger.csv", "usage.jsonl", "sidecar.lock"):
            path = root / name
            if path.is_symlink() or path.resolve() != path:
                raise ValueError(f"Choose a project with its own {W.STATE_DIR_NAME}/{name} instead of a link.")
        instance = InstanceLock(root)
        if not instance.acquire():
            other = instance.running_port()
            if other and _ping(other):
                raise AlreadyRunning(other)
            raise ValueError("Another Sidecar holds this folder's lock. Close it and try again.")
        try:
            cfg = cfg or W.load_config(project)
            if self.w:
                self.w.save_state()
            keys = {}
            for provider in W.PROVIDERS:
                try:
                    keys[provider] = self.vault.for_provider(provider).get() or ""
                except W.KeyVaultError as e:
                    print(f"{provider.capitalize()} keyring error: {e}")
                    keys[provider] = ""
            w = W.Sidecar(root=root, repo=project, claude_cmd=self.claude_cmd, api_key=keys["claude"],
                          openai_key=keys["codex"], cfg=cfg, permission_mode=self.permission_mode, started=False)
            if self.codex_cmd:
                w.codex_cmd = self.codex_cmd
            instance.write_info(self.port)
        except Exception:
            instance.release()
            raise
        previous = self.instance
        self.instance, self.w = instance, w
        self.token = secrets.token_urlsafe(32)  # stale tabs cannot act on another project's queue
        if previous:
            previous.release()
        w.log(f"Sidecar page started at http://127.0.0.1:{self.port}/")
        try:
            print(f"Selected project: {project}", flush=True)
        except (OSError, UnicodeError):
            pass  # The switch succeeded even if a redirected console cannot display the path.

    def allowed_hosts(self) -> set[str]:
        return {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    def state(self) -> dict:
        with self.lock:
            if not self.w:
                return {"project": None, "suggested": str(Path.cwd()), "started": False, "setup_prompt": ""}
            s = self.w.page_state()
            s["quitting"] = self.quit.is_set()
            s["project"] = str(self.w.repo)
            s["prices_date"] = W.PRICES_DATE
            error = self.w.queue_error()
            s["setup_prompt"] = "" if error else W.setup_prompt(self.w.repo, self.w.root, f"http://127.0.0.1:{self.port}")
            if error:
                s.update(alert=error, status="queue unavailable", blocked=error)
            return s

    def act(self, name: str, body: dict) -> dict:
        if name not in ACTIONS:
            raise LookupError(name)
        if name == "browse":
            if not self.browsing.acquire(blocking=False):
                raise ValueError("A folder browser is already open.")
            try:
                return {"path": browse_folder()}
            finally:
                self.browsing.release()
        with self.lock:
            w = self.w
            if self.quit.is_set() and name != "quit":
                raise ValueError("Sidecar is closing.")
            if name == "project":
                path = body.get("path")
                if not isinstance(path, str) or not path.strip() or "\x00" in path:
                    raise ValueError("Choose a project folder.")
                try:
                    self.select_project(Path(path.strip().strip('"')))
                except (OSError, RuntimeError):
                    raise ValueError("Cannot open this project. Check the folder and write permissions.") from None
                return {"ok": True}
            if name == "quit":
                if w:
                    w.log("Quit: stopping running jobs (their spend so far is counted).")
                self.quit.set()
                return {"ok": True}
            if not w:
                raise ValueError("Choose a project first.")
            if name == "provider":
                w.set_provider(body.get("provider"))
                return {"ok": True}
            if name in ("setup/key", "forget"):
                provider = body.get("provider", "claude")
                vault = self.vault.for_provider(provider)
                key_name = "OpenAI" if W.key_slot(provider) == "codex" else "Anthropic"
            if name == "setup/key":
                if not isinstance(body.get("key"), str):
                    raise ValueError("paste the whole key, with no spaces")
                key = body["key"].strip()
                if not key or len(key) > 500 or any(c.isspace() for c in key):
                    raise ValueError("paste the whole key, with no spaces")
                if (W.key_slot(provider) == "codex" and key.startswith("sk-ant-")) or (
                        provider == "claude" and key.startswith("sk-") and not key.startswith("sk-ant-")):
                    raise ValueError("This looks like a key for the other provider. Check the selected provider.")
                first = not w.has_key()
                vault.set(key)
                w.set_key(key, provider)
                if first and w.state["provider"] is None and W.key_slot(provider) != W.key_slot(w.default_provider):
                    w.set_provider(provider)
                w.log(f"{key_name} API key saved.")
                return {"ok": True, "message": f"{key_name} key saved."}
            if name == "forget":
                if any(W.key_slot(r.job.provider) == W.key_slot(provider) for r in w.running.values()):
                    raise ValueError(f"stop the jobs using the {key_name} key first")
                vault.delete()
                w.set_key(None, provider)
                if not w.has_key():
                    w.started = False
                w.log(f"{key_name} API key forgotten.")
                return {"ok": True}
            if name == "key_cap":
                if "cap" not in body:
                    raise ValueError("specify a key cap or null to remove it")
                w.set_key_cap(body.get("provider"), body["cap"])
                return {"ok": True, "message": "Key cap removed." if body["cap"] is None else "Key cap saved."}
            if name == "cap":
                cap, restart = body.get("cap"), body.get("restart", False)
                if not isinstance(restart, bool):
                    raise ValueError("restart must be true or false")
                try:
                    cap = float("" if isinstance(cap, bool) else cap)
                except (TypeError, ValueError):
                    raise ValueError("type the cap as a number of dollars") from None
                w.set_cap(cap, restart=restart)
                return {"ok": True}
            if name == "parallel":
                n = body.get("parallel")
                if isinstance(n, str) and n.strip().isdigit():
                    n = int(n.strip())
                if isinstance(n, float) and n.is_integer():
                    n = int(n)
                w.set_parallel(n)  # ValueError (shown to the page) unless a whole number 1-10
                return {"ok": True}
            if name == "start":  # also resumes after Pause
                if error := w.queue_error():
                    raise ValueError(error)
                if w.state["cap"] is None or not w.has_key():
                    raise ValueError(w.blocked_reason())
                w.started = True
                w.paused = False
                w.log("Started. Jobs in the queue run now.")
                w.safe_tick()  # do not wait for the next scheduler second
                return {"ok": True}
            if name == "pause":
                w.paused = True
                w.log("Paused: no new jobs start. Running jobs carry on.")
                return {"ok": True}
            if name in ("continue", "retry"):
                job_id = body.get("id")
                if not isinstance(job_id, str) or not W.SESSION_RE.fullmatch(job_id):
                    raise ValueError("invalid job id")
                if name == "continue":
                    message = body.get("message")
                    if not isinstance(message, str) or not message.strip():
                        raise ValueError("type a follow-up message")
                    w.continue_job(job_id, message)
                else:
                    w.retry(job_id)
                return {"ok": True, "message": "Job queued."}
            if name == "stop_job":
                job_id = str(body.get("id") or "")
                if not W.SESSION_RE.match(job_id) or not w.stop_job(job_id):
                    raise ValueError("that job is not running")
                return {"ok": True}
        raise LookupError(name)


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = W.APP_NAME
        sys_version = ""

        def log_message(self, fmt, *args):  # quiet: no request log in the console
            pass

        def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8", extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj).encode("utf-8"))

        def _host_ok(self) -> bool:
            if self.headers.get("Host", "") not in app.allowed_hosts():
                self._json(403, {"error": "wrong host"})
                return False
            return True

        def _token_ok(self) -> bool:
            if not hmac.compare_digest(self.headers.get(TOKEN_HEADER, "").encode("utf-8"), app.token.encode("utf-8")):
                self._json(403, {"error": "missing or wrong page token; reload the page"})
                return False
            return True

        def _failed(self, e: Exception) -> None:
            """A file in use or a bug: answer, so the page can say so instead of losing the connection."""
            if isinstance(e, ConnectionError):
                return  # the browser went away
            if app.w:
                app.w.log(f"{urlparse(self.path).path} failed ({type(e).__name__}: {e})")
            self._json(500, {"error": f"Sidecar could not do that ({type(e).__name__}). See .sidecar/sidecar.log."})

        def do_OPTIONS(self):
            self._json(405, {"error": "not allowed"})

        def do_PUT(self):
            self._json(405, {"error": "not allowed"})

        do_DELETE = do_PATCH = do_PUT

        def do_GET(self):
            if not self._host_ok():
                return
            url = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            if url.path == "/":
                nonce = secrets.token_urlsafe(16)
                html = PAGE.read_text(encoding="utf-8").replace("__SIDECAR_TOKEN__", app.token).replace("__NONCE__", nonce)
                csp = (
                    f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
                    "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
                )
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8", {"Content-Security-Policy": csp})
                return
            if url.path == "/api/ping":  # the second start asks this; holds nothing private
                self._json(200, {"sidecar": True})
                return
            if not url.path.startswith("/api/"):
                self._json(404, {"error": "not found"})
                return
            try:
                with app.lock:
                    if not self._token_ok():
                        return
                    w = app.w
                    data = app.state() if url.path == "/api/state" else None
                if data is None:
                    # Old reports and logs can be large. Read them without holding up the cap checks.
                    if not w:
                        raise ValueError("Choose a project first.")
                    if url.path == "/api/report":
                        info = w.job_info(q.get("id", ""))
                        if not info:
                            self._json(404, {"error": "no finished job with that id"})
                            return
                        data = {"meta": info["meta"], "sections": info["sections"], "path": str(info["path"])}
                    elif url.path == "/api/handover":
                        for _ in range(5):  # the job may start again or end while its files are read
                            with app.lock:
                                mark = w.run_mark(q.get("id", ""))
                            failed = None
                            try:
                                data = {"text": w.handover(q.get("id", ""))}
                            except (OSError, ValueError) as e:
                                failed = e
                            with app.lock:
                                if mark == w.run_mark(q.get("id", "")):
                                    if failed:
                                        raise failed
                                    break
                        else:
                            raise ValueError("This job is changing. Try again.")
                    elif url.path == "/api/usage":
                        data = w.usage()
                    else:
                        self._json(404, {"error": "not found"})
                        return
                    if not self._token_ok():  # the project changed meanwhile
                        return
                self._json(200, data)
            except ValueError as e:
                self._json(400, {"error": str(e)})
            except Exception as e:
                self._failed(e)

        def do_POST(self):
            if not self._host_ok():
                return
            url = urlparse(self.path)
            if not url.path.startswith("/api/"):
                self._json(404, {"error": "not found"})
                return
            if self.headers.get("Origin", "") != f"http://{self.headers.get('Host', '')}":
                self._json(403, {"error": "wrong origin"})
                return
            if not self._token_ok():
                return
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                self._json(415, {"error": "send JSON"})
                return
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = -1
            if not 0 <= n <= MAX_BODY:
                self._json(413, {"error": "request too big"})
                return
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                self._json(400, {"error": "bad JSON"})
                return
            try:
                name = url.path[5:]
                if name == "browse":
                    result = app.act(name, body)
                else:
                    with app.lock:
                        # The project could have changed while the body was arriving.
                        if not self._token_ok():
                            return
                        result = app.act(name, body)
                self._json(200, result)
            except LookupError:
                self._json(404, {"error": "no such action"})
            except (ValueError, W.KeyVaultError) as e:
                self._json(400, {"error": app.w.redact(str(e)) if app.w else str(e)})
            except Exception as e:
                self._failed(e)

    return Handler


def _ping(port: int) -> bool:
    import http.client

    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        c.request("GET", "/api/ping", headers={"Host": f"127.0.0.1:{port}"})
        r = c.getresponse()
        return r.status == 200 and json.loads(r.read(1024) or b"{}") == {"sidecar": True}
    except (OSError, ValueError, http.client.HTTPException):
        return False


def tick_loop(app: App) -> None:
    while not app.quit.is_set():
        with app.lock:
            if app.quit.is_set():
                break
            if app.w:
                app.w.safe_tick()
        app.quit.wait(1.0)


def serve(
    project: Path | None,
    port: int,
    vault,
    claude_cmd: list[str],
    root: Path | None = None,
    cfg: W.Config | None = None,
    permission_mode: str = W.DEFAULT_PERMISSION_MODE,
    open_browser: bool = True,
    ready: threading.Event | None = None,
    app_out: list | None = None,
    codex_cmd: list[str] | None = None,
) -> int:
    def reopen(other: int) -> int:
        url = f"http://127.0.0.1:{other}/"
        print(f"Sidecar already serves {url} Check the current project beside Start. "
              "Use Change project to switch after running jobs finish.")
        if project:
            print(f"Requested folder: {project}. The running dashboard was left unchanged.")
        if open_browser:
            webbrowser.open(url + "#relaunch")
        return 0

    try:
        httpd = LocalServer(("127.0.0.1", port), BaseHTTPRequestHandler)
    except OSError:
        if port and _ping(port):
            return reopen(port)
        print(f"Port {port} on 127.0.0.1 is taken by another program. Start Sidecar with --port <another number>.")
        return 1
    real_port = httpd.server_address[1]
    app = App(vault, real_port, claude_cmd, codex_cmd, permission_mode)
    try:
        if project is not None:
            try:
                app.select_project(Path(project).resolve(), root, cfg)
            except AlreadyRunning as e:
                return reopen(e.port)
            except (ValueError, OSError) as e:
                print(f"Cannot open project: {e}")
                return 2
        httpd.RequestHandlerClass = make_handler(app)
        httpd.daemon_threads = True
        if app_out is not None:
            app_out.append(app)
        url = f"http://127.0.0.1:{real_port}/"
        print(f"Sidecar page: {url}\nClosing the browser tab does not stop Sidecar. Click Quit on the page, or close this window.")
        ticker = threading.Thread(target=tick_loop, args=(app,), daemon=True)
        ticker.start()
        web = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.25}, daemon=True)
        web.start()
        if ready is not None:
            ready.set()
        if open_browser:
            webbrowser.open(url)
        try:
            while ticker.is_alive():
                ticker.join(0.5)
        except KeyboardInterrupt:
            pass
        with app.lock:
            app.quit.set()
            if app.w:
                if app.w.running:
                    app.w.kill_all()
                app.w.save_state()
        time.sleep(0.3)  # lets the page read the last state
        httpd.shutdown()
        print("Sidecar stopped.")
        return 0
    finally:
        httpd.server_close()
        if app.instance:
            app.instance.release()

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

# The only things the page can ask for: the first-run steps (key, cap), jobs at once, the top-bar
# buttons and stopping one job. Nothing else is an action; Sidecar never writes outside .sidecar/ for the page.
ACTIONS = ("setup/key", "forget", "provider", "cap", "parallel", "start", "pause", "quit", "stop_job", "continue", "retry")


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


class App:
    """Holds the Sidecar, its key vault and the page's per-run token. All actions go through act()."""

    def __init__(self, sidecar: W.Sidecar, vault, port: int):
        self.w = sidecar
        self.vault = vault
        self.port = port
        self.token = secrets.token_urlsafe(32)
        self.quit = threading.Event()
        self.lock = sidecar._lock

    def allowed_hosts(self) -> set[str]:
        return {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    def state(self) -> dict:
        with self.lock:
            s = self.w.page_state()
        s["quitting"] = self.quit.is_set()
        s["project"] = str(self.w.repo)
        s["prices_date"] = W.PRICES_DATE
        # The "Get set up" button copies this; absolute paths so a coding session can act on it as is.
        s["setup_prompt"] = W.setup_prompt(self.w.repo, self.w.root, f"http://127.0.0.1:{self.port}")
        return s

    def act(self, name: str, body: dict) -> dict:
        if name not in ACTIONS:
            raise LookupError(name)
        w = self.w
        with self.lock:
            if name == "provider":
                w.set_provider(body.get("provider"))
                return {"ok": True}
            if name in ("setup/key", "forget"):
                provider = body.get("provider", "claude")
                vault = self.vault.for_provider(provider)
            if name == "setup/key":
                if not isinstance(body.get("key"), str):
                    raise ValueError("paste the whole key, with no spaces")
                key = body["key"].strip()
                if not key or len(key) > 500 or any(c.isspace() for c in key):
                    raise ValueError("paste the whole key, with no spaces")
                if (provider == "codex" and key.startswith("sk-ant-")) or (
                        provider == "claude" and key.startswith("sk-") and not key.startswith("sk-ant-")):
                    raise ValueError("This looks like a key for the other provider. Check the selected provider.")
                first = not w.has_key()
                vault.set(key)
                w.set_key(key, provider)
                if first and w.state["provider"] is None and provider != w.default_provider:
                    w.set_provider(provider)
                w.log(f"{provider.capitalize()} API key saved.")
                return {"ok": True, "message": f"{provider.capitalize()} key saved."}
            if name == "forget":
                if any(r.job.provider == provider for r in w.running.values()):
                    raise ValueError(f"stop the running {provider} jobs first")
                vault.delete()
                w.set_key(None, provider)
                if not w.has_key():
                    w.started = False
                w.log(f"{provider.capitalize()} API key forgotten.")
                return {"ok": True}
            if name == "cap":
                try:
                    cap = float(body.get("cap"))
                except (TypeError, ValueError):
                    raise ValueError("type the cap as a number of dollars") from None
                w.set_cap(cap, restart=bool(body.get("restart")))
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
                if w.state["cap"] is None or not w.has_key():
                    raise ValueError(w.blocked_reason())
                w.started = True
                w.paused = False
                w.log("Started. Jobs in the queue run now.")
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
            if name == "quit":
                w.log("Quit: stopping running jobs (their spend so far is counted).")
                self.quit.set()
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
            if not hmac.compare_digest(self.headers.get(TOKEN_HEADER, ""), app.token):
                self._json(403, {"error": "missing or wrong page token; reload the page"})
                return False
            return True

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
            if not self._token_ok():
                return
            try:
                if url.path == "/api/state":
                    self._json(200, app.state())
                elif url.path == "/api/log":
                    self._json(200, app.w.read_log(q.get("id", ""), int(q.get("from", "0") or 0)))
                elif url.path == "/api/report":
                    info = app.w.job_info(q.get("id", ""))
                    if not info:
                        self._json(404, {"error": "no finished job with that id"})
                        return
                    self._json(200, {"meta": info["meta"], "sections": info["sections"], "path": str(info["path"]), "agents": info["agents"], "tokens": info["tokens"]})
                elif url.path == "/api/handover":
                    self._json(200, {"text": app.w.handover(q.get("id", ""))})
                elif url.path == "/api/usage":
                    with app.lock:
                        self._json(200, app.w.usage())
                else:
                    self._json(404, {"error": "not found"})
            except ValueError as e:
                self._json(400, {"error": str(e)})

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
                self._json(200, app.act(url.path[5:], body))
            except LookupError:
                self._json(404, {"error": "no such action"})
            except (ValueError, W.KeyVaultError) as e:
                self._json(400, {"error": app.w.redact(str(e))})

    return Handler


def _ping(port: int) -> bool:
    import http.client

    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        c.request("GET", "/api/ping", headers={"Host": f"127.0.0.1:{port}"})
        r = c.getresponse()
        return r.status == 200 and json.loads(r.read() or b"{}").get("sidecar") is True
    except (OSError, ValueError):
        return False


def tick_loop(app: App, stop: threading.Event) -> None:
    w = app.w
    while not stop.is_set():
        with app.lock:
            w.safe_tick()
            done = w.stopping and not w.running
        if done or app.quit.is_set():
            break
        stop.wait(1.0)


def serve(
    project: Path,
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
    project = Path(project)
    root = Path(root) if root else project / W.STATE_DIR_NAME
    lock = InstanceLock(root)
    if not lock.acquire():
        other = lock.running_port()
        if other and _ping(other):
            print(f"Sidecar is already running on this folder: http://127.0.0.1:{other}/ (opening it).")
            if open_browser:
                webbrowser.open(f"http://127.0.0.1:{other}/")
            return 0
        print("Another Sidecar holds this folder's lock but does not answer. Close it, then try again.")
        return 1
    try:
        try:
            httpd = LocalServer(("127.0.0.1", port), BaseHTTPRequestHandler)
        except OSError:
            print(f"Port {port} on 127.0.0.1 is taken by another program. Start Sidecar with --port <another number>.")
            return 1
        keys = {}
        for provider in W.PROVIDERS:
            try:
                keys[provider] = vault.for_provider(provider).get() or ""
            except W.KeyVaultError as e:
                print(f"{provider.capitalize()} keyring error: {e}")
                keys[provider] = ""
        w = W.Sidecar(root=root, repo=project, claude_cmd=claude_cmd, api_key=keys["claude"],
                      openai_key=keys["codex"], cfg=cfg, permission_mode=permission_mode, started=False)
        if codex_cmd:
            w.codex_cmd = codex_cmd
        real_port = httpd.server_address[1]
        app = App(w, vault, real_port)
        httpd.RequestHandlerClass = make_handler(app)
        httpd.daemon_threads = True
        lock.write_info(real_port)
        if app_out is not None:
            app_out.append(app)
        url = f"http://127.0.0.1:{real_port}/"
        print(f"Sidecar page: {url}\nClosing the browser tab does not stop Sidecar. Click Quit on the page, or close this window.")
        w.log(f"Sidecar page started at {url}")
        stop = threading.Event()
        ticker = threading.Thread(target=tick_loop, args=(app, stop), daemon=True)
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
        stop.set()
        with app.lock:
            if w.running:
                w.kill_all()
            w.save_state()
        time.sleep(0.3)  # lets the page read the last state
        httpd.shutdown()
        httpd.server_close()
        print("Sidecar stopped.")
        return 0
    finally:
        lock.release()

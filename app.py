"""
app.py — The watcher's process on Bay 2: starts its threads and answers its version.

Run on the Mac that has Mocha TN5250 open and logged in (the LaunchAgent
`com.antigravity.pickd-app` runs it through scripts/start_pickd.py):

    python3 app.py

It starts three threads and serves one thing:

- the auto-scanner (auto_scanner.py): new orders, orders asked from PickD, the
  stock rereads, the bike catalogue and the dealers' phones, in that order;
- the auto-update (auto_update.py): a merge to main is the deploy;
- the door (door.py): publishes the captures to PickD and executes what PickD asks;
- `GET /api/version` on 127.0.0.1: the git SHA running, so update.sh can check the
  restart picked up the new build, and start_pickd.py / status.sh can see it is up.

Until 10 dec 2026 this file was also a web UI (capture by hand, archive, send,
maintenance, update button). Nobody had opened it since 6 nov 2026, when orders
started being asked from PickD, so it was removed with Flask.
"""

from __future__ import annotations  # PEP 563: keep "dict | None" annotations working on Python 3.9

import json
import logging
import os
import signal
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()  # must run before importing modules that read env at import time

import auto_scanner  # noqa: E402
import auto_update  # noqa: E402
import door  # noqa: E402
import work_listener  # noqa: E402
from auto_scanner import start_auto_scanner, stop_auto_scanner  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("pickd-app")


def _build_version() -> str:
    """Git short SHA of the running code, served at /api/version so update.sh can
    verify the restart actually picked up the new build (an answering server is
    NOT proof: a stale process or a LaunchAgent pointing at another clone answers
    too)."""
    repo = str(Path(__file__).resolve().parent)
    # LaunchAgents run with a minimal PATH that usually lacks git (often only in
    # Homebrew), so try the common absolute locations too — otherwise the served
    # version is "unknown" and update.sh can't confirm the restart took the new build.
    for git in ("git", "/usr/bin/git", "/opt/homebrew/bin/git", "/usr/local/bin/git"):
        try:
            out = subprocess.run(
                [git, "-C", repo, "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                timeout=3,
                check=True,
            )
            sha = out.stdout.strip()
            if sha:
                return sha
        except Exception:  # noqa: BLE001
            continue
    return "unknown"


BUILD_VERSION = _build_version()

# 5757 dodges macOS AirPlay (5000/7000); override with PICKD_PORT.
PORT = int(os.environ.get("PICKD_PORT", "5757"))
# Only loopback hosts are valid: rejecting other Host headers blocks DNS
# rebinding. The server is bound to 127.0.0.1, so the network never reaches it.
_ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}


class Handler(BaseHTTPRequestHandler):
    """`/` and `/api/version` answer the build; anything else is a 404."""

    def do_GET(self) -> None:  # noqa: N802 — the name http.server calls
        if self.headers.get("Host") not in _ALLOWED_HOSTS:
            self._send(403, {"error": "forbidden"})
        elif self.path in ("/", "/api/version"):
            self._send(200, {"version": BUILD_VERSION})
        else:
            self._send(404, {"error": "not found"})

    def _send(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        # status.sh and update.sh poll every second: not worth a log line each.
        pass


def make_server(port: int = PORT) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def shutdown_services(*, timeout: float = 6.0) -> None:
    """Stop all workers in order: signal everyone, stop listener, then join threads."""
    door.signal_stop_door()
    stop_auto_scanner()
    auto_update.stop_auto_update()

    if not work_listener.stop_listener(timeout=timeout):
        log.warning("app: work_listener did not stop within %.1fs", timeout)

    deadline = time.monotonic() + max(0.0, timeout)
    for name, thread in (
        ("door", door._thread),
        ("auto-scanner", auto_scanner._thread),
        ("auto-update", auto_update._thread),
    ):
        if thread is None or thread is threading.current_thread():
            continue
        remaining = max(0.0, deadline - time.monotonic())
        thread.join(timeout=remaining)
        if thread.is_alive():
            log.warning("app: %s thread did not stop within %.1fs", name, timeout)


def run() -> None:
    start_auto_scanner()
    # A merge to main is the deploy: this watches origin and runs update.sh, but
    # only when no capture is running and nobody is using the Mac. See auto_update.py.
    auto_update.start_auto_update()
    # The door: publish the scan cache to PickD, execute the requests PickD makes.
    door.start_door()

    server = make_server()

    def _shutdown_handler(signum, frame) -> None:
        threading.Thread(target=server.shutdown, daemon=True, name="app-shutdown").start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _shutdown_handler)
        except ValueError:
            pass  # not running on the main thread

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        shutdown_services()


if __name__ == "__main__":
    run()

"""
/api/version serves the running build's git SHA: update.sh compares it with the
repo after a restart, and start_pickd.py / status.sh only need an answer on `/`.
Any Host other than loopback is refused (DNS rebinding).
"""

import json
import os
import re
import sys
import threading
import urllib.error
import urllib.request

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import app as appmod  # noqa: E402


@pytest.fixture()
def server(monkeypatch):
    srv = appmod.make_server(port=0)
    port = srv.server_address[1]
    monkeypatch.setattr(appmod, "_ALLOWED_HOSTS", {f"127.0.0.1:{port}"})
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{port}"
    srv.shutdown()
    srv.server_close()


def _get(url):
    with urllib.request.urlopen(url, timeout=3) as r:
        return r.status, json.loads(r.read())


def test_api_version_serves_the_build_sha(server):
    status, body = _get(server + "/api/version")
    assert status == 200
    assert body["version"] == appmod.BUILD_VERSION
    assert re.fullmatch(r"[0-9a-f]{7,12}|unknown", body["version"])


def test_root_answers_so_the_launcher_sees_it_up(server):
    status, body = _get(server + "/")
    assert status == 200 and body["version"] == appmod.BUILD_VERSION


def test_anything_else_is_404(server):
    with pytest.raises(urllib.error.HTTPError) as e:
        _get(server + "/api/orders")
    assert e.value.code == 404


def test_a_foreign_host_is_refused(server):
    req = urllib.request.Request(server + "/api/version", headers={"Host": "evil.example"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req, timeout=3)
    assert e.value.code == 403

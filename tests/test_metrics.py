import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from smart_run import metrics
from smart_run.metrics import Metrics, collect, collect_all

GOOD = {
    "/api/5/load": {"min1": 2.0, "min5": 1.0, "cpucore": 8, "_levels": {}},
    "/api/5/cpu": {"total": 25.0, "_levels": {}},
    "/api/5/mem": {"total": 1000, "available": 400},
    "/api/5/gpu": {"_key": "gpu_id", "data": [{"gpu_id": "nvidia0", "name": "RTX", "proc": 50, "mem": 20}]},
}


@pytest.fixture
def glances():
    """A real HTTP server; change .replies, .delay or .password in a test."""

    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, body, headers=()):
            self.send_response(code)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            ok = self.headers.get("Authorization", "").startswith("Basic ")
            server.logins.append(self.headers.get("Authorization"))
            self.reply(200 if ok else 401, json.dumps({"access_token": "tok"}).encode())

        def do_GET(self):
            time.sleep(server.delay)
            if server.password and self.headers.get("Authorization") != "Bearer tok":
                return self.reply(401, b"{}")
            if server.redirect:
                return self.reply(302, b"", [("Location", server.redirect)])
            value = server.replies.get(self.path)
            if value is None:
                return self.reply(404, b"{}")
            self.reply(200, value if isinstance(value, bytes) else json.dumps(value).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.replies, server.delay, server.password, server.redirect, server.logins = dict(GOOD), 0, False, None, []
    server.url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    yield server
    server.shutdown()


@pytest.fixture
def no_probe(monkeypatch):
    monkeypatch.setattr(metrics, "probe", lambda host, gpu: Metrics(True, "ssh_fallback", cores=1))


def remote(config, url, **extra):
    return config(a={"glances": {"url": url, **extra}}).host("a")


def test_glances_reply(config, glances):
    m = collect(remote(config, glances.url), gpu=False)
    assert (m.online, m.source, m.load1, m.cores, m.cpu_percent) == (True, "glances", 2.0, 8, 25.0)
    assert (m.mem_total, m.mem_available) == (1000, 400)


def test_missing_load_is_fine(config, glances):
    glances.replies["/api/5/load"] = {"cpucore": 8}
    m = collect(remote(config, glances.url), gpu=False)
    assert (m.source, m.load1, m.cpu_percent) == ("glances", None, 25.0)


@pytest.mark.parametrize("path, value", [
    ("/api/5/mem", {"total": 1000}),
    ("/api/5/mem", {"total": "1000", "available": 1}),
    ("/api/5/mem", {"total": 0, "available": 0}),
    ("/api/5/mem", [1, 2]),
    ("/api/5/mem", b"<html>"),
    ("/api/5/mem", b"x" * 2_000_000),
    ("/api/5/mem", None),
])
def test_unusable_glances_falls_back(config, glances, no_probe, path, value):
    glances.replies[path] = value
    assert collect(remote(config, glances.url), gpu=False).source == "ssh_fallback"


def test_no_cpu_reading_at_all_falls_back(config, glances, no_probe):
    glances.replies["/api/5/load"] = glances.replies["/api/5/cpu"] = {}
    assert collect(remote(config, glances.url), gpu=False).source == "ssh_fallback"


def test_redirect_is_not_followed(config, glances, no_probe):
    glances.redirect = glances.url + "/elsewhere"
    assert collect(remote(config, glances.url), gpu=False).source == "ssh_fallback"


def test_slow_glances_stops_at_the_limit(config, glances, no_probe):
    glances.delay = 0.9  # each reply is quick enough alone, all of them are not
    start = time.monotonic()
    assert collect(remote(config, glances.url), gpu=False).source == "ssh_fallback"
    assert time.monotonic() - start < 2.6


def test_password(config, glances, no_probe, tmp_path):
    glances.password = True
    assert collect(remote(config, glances.url), gpu=False).source == "ssh_fallback"
    secret = tmp_path / "pass"
    secret.write_text("hunter2\n")
    m = collect(remote(config, glances.url, password_file=str(secret)), gpu=False)
    assert m.source == "glances"
    assert glances.logins == ["Basic Z2xhbmNlczpodW50ZXIy"]


def test_missing_password_file_falls_back(config, glances, no_probe):
    assert collect(remote(config, glances.url, password_file="nope"), gpu=False).source == "ssh_fallback"


def test_probe_on_this_machine(config):
    m = collect(config().local, gpu=True)
    assert (m.online, m.source) == (True, "local_probe")
    assert m.cores >= 1 and 0 < m.mem_available < m.mem_total
    assert m.load1 is not None or 0 <= m.cpu_percent <= 100


def test_unreachable_host_is_offline_not_an_error(config):
    cfg = config(a={"ssh": "nobody@192.0.2.1", "glances": {"url": "http://127.0.0.1:9"}})
    result = collect_all(cfg.hosts, gpu=False)
    assert result["local"].online
    assert not result["a"].online and result["a"].error


def test_gpu_request_uses_the_probe_for_memory(config, glances, monkeypatch):
    gpu = metrics.Gpu("RTX", 8000, 6000, 0.25, 0.5)
    monkeypatch.setattr(metrics, "probe", lambda host, gpu_: Metrics(True, "ssh_fallback", cores=1, gpus=(gpu,)))
    m = collect(remote(config, glances.url), gpu=True)
    assert (m.source, m.gpus) == ("glances", (gpu,))


def test_gpu_request_when_the_probe_fails_keeps_glances(config, glances, monkeypatch):
    monkeypatch.setattr(metrics, "probe", lambda host, gpu_: Metrics(False, "ssh_fallback", error="down"))
    (gpu,) = collect(remote(config, glances.url), gpu=True).gpus
    assert (gpu.name, gpu.free_mb, gpu.used, gpu.util) == ("RTX", None, 0.2, 0.5)

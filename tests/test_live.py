import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from runspare import live, probe, stats
from runspare.config import ConfigError
from runspare.session import BOOTSTRAP

from conftest import OS
from test_cli import cli  # noqa: F401

PY = sys._base_executable


def wait_for(ready, seconds):
    end = time.monotonic() + seconds
    while not ready():
        assert time.monotonic() < end
        time.sleep(0.05)


@pytest.fixture
def monitor(config, monkeypatch):
    """The real probe runs as a local process instead of over SSH. Put a host's own program in .programs."""
    programs, started = {}, []
    monkeypatch.setattr(live, "ssh_argv", lambda host: started.append(host.alias) or programs.get(host.alias, [PY, "-c", BOOTSTRAP]))
    monkeypatch.setattr(live, "RETRY_SECONDS", 0.2)
    made = []

    def make(**hosts):
        m = live.Monitor(config(top={"live_seconds": 1}, local={"os": OS}, **{name: {"os": OS} for name in hosts}))
        m.programs, m.started = programs, started
        programs.update({k: v for k, v in hosts.items() if v})
        made.append(m)
        m.start()
        return m

    yield make
    for m in made:
        m.stop()


def host(m, name):
    return next(h for h in m.snapshot()["hosts"] if h["name"] == name)


def test_every_machine_sends_readings_over_one_connection(monitor):
    m = monitor(a=None)
    wait_for(lambda: all(len(host(m, n)["points"]) >= 2 for n in ("local", "a")), 30)
    for name in ("local", "a"):
        got = host(m, name)
        assert got["online"] and got["cores"] >= 1 and 0 < got["memory_used_gb"] < got["memory_gb"]
        assert all(0 <= p[1] <= 1 and 0 <= p[2] <= 1 for p in got["points"])
    assert m.started == ["a"] and m.snapshot()["next"] in ("local", "a")
    (process,) = m.processes.values()
    m.stop()
    assert process.poll() is not None


def test_a_broken_machine_is_shown_and_tried_again(monitor):
    m = monitor(a=[PY, "-c", "import sys; sys.exit('no route')"], b=[PY, "-c", "print('Welcome!')"], c=[PY, "-c", "print('[1]')"])
    wait_for(lambda: m.started.count("a") >= 3 and host(m, "b")["error"] and host(m, "c")["error"] and host(m, "local")["points"], 30)
    assert not host(m, "a")["online"] and "no route" in host(m, "a")["error"]
    assert host(m, "local")["online"] and m.snapshot()["next"] == "local"


def test_temperature(config):
    m = live.Monitor(config(a={}, b={}, c={}))
    data = {"cores": 4, "cpu_percent": 5, "mem_total": 8, "mem_available": 4, "gpus": [{"name": "G", "util": 1, "temp": 51.0}]}
    m._add(m.cfg.local, {**data, "temp": 69.0, "temp_sure": False})
    m._add(m.cfg.hosts[1], {**data, "temp": 55, "temp_sure": True})
    m._add(m.cfg.hosts[2], {**data, "temp": float("nan"), "temp_sure": "yes"})  # untrusted
    m._add(m.cfg.hosts[3], data)
    got = m.snapshot()["hosts"]
    assert [(h["points"][0][4], h["temp_sure"]) for h in got] == [(0.69, False), (0.55, True), (None, False), (None, False)]
    assert got[0]["gpu"]["temp"] == 51


def test_the_page_tells_when_the_next_job_waits(config):
    from runspare import waiting
    from runspare.scoring import Decision

    m = live.Monitor(config(top={"max_wait_minutes": 10}, a={}))
    data = {"cores": 4, "mem_total": 100, "mem_available": 50}
    for h, cpu in zip(m.cfg.hosts, (95, 20)):
        m._add(h, {**data, "cpu_percent": cpu})
    got = m.snapshot()
    assert (got["next"], got["full"], got["waiting"]) == ("a", False, [])
    m._add(m.cfg.hosts[1], {**data, "cpu_percent": 95})
    line = waiting.Line({"project": "p", "command": "make", "agent": "Codex", "session": "0123456789"})
    line.take(["a"], {}, lambda reasons: Decision(None), late=False)
    got = m.snapshot()
    line.leave()
    assert (got["next"], got["full"]) == (None, True)
    assert [(t["command"], t["project"], t["session"]) for t in got["waiting"]] == [("make", "p", "Codex 01234567")]


def test_linux_temperature_prefers_the_processor(tmp_path):
    def write(path, text):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)

    assert probe._linux_temperature(str(tmp_path)) is None
    write("thermal/thermal_zone0/temp", "20000\n")
    write("thermal/thermal_zone1/temp", "broken")
    assert probe._linux_temperature(str(tmp_path)) == (20, False)
    write("hwmon/hwmon0/name", "nvme\n")
    write("hwmon/hwmon0/temp1_input", "90000\n")
    write("hwmon/hwmon1/name", "k10temp\n")
    write("hwmon/hwmon1/temp1_input", "61500\n")
    assert probe._linux_temperature(str(tmp_path)) == (61.5, True)


def test_closing_a_connection_twice_at_once():
    process = subprocess.Popen([PY, "-c", "input()"], stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    real = process.stdin

    class Racing:
        def close(self):
            real.close()
            raise ValueError("PyMemoryView_FromBuffer(): info->buf must not be NULL")  # seen when another thread closes it too

    process.stdin = Racing()
    live._end(process)
    assert process.poll() is not None


def test_silence_counts_as_offline(monitor):
    m = monitor()
    wait_for(lambda: host(m, "local")["online"], 30)
    m.stop()
    m.seen["local"] -= 60
    assert not host(m, "local")["online"] and "no answer" in host(m, "local")["error"]


def test_the_speed_is_a_setting(config, monkeypatch):
    assert config().live_seconds == 5 and b"watch(sys.stdin.buffer, 30)" in live.stream_program(30)
    asked = []
    monkeypatch.setattr(live.probe, "readings", lambda seconds: asked.append(seconds) or [])
    m = live.Monitor(config(top={"live_seconds": 30}))
    m._local(m.cfg.local)
    assert asked == [30] and m.snapshot()["every"] == 30
    for wrong in (0, 61):
        with pytest.raises(ConfigError):
            config(top={"live_seconds": wrong})


def test_the_probe_stops_when_the_connection_does():
    source = live.stream_program(1)
    process = subprocess.Popen([PY, "-c", BOOTSTRAP], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    process.stdin.write(source)
    process.stdin.flush()
    assert json.loads(process.stdout.readline())["cores"] >= 1
    process.stdin.close()
    process.wait(10)
    process.stdout.close()


def test_the_probe_stops_after_silence():
    code = "import probe, sys; probe.SILENCE_SECONDS = 1; probe.watch(sys.stdin.buffer, 0.5)"
    process = subprocess.Popen([PY, "-c", code], cwd=Path(probe.__file__).parent, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
    assert process.wait(20) == 0  # although stdin is still open
    process.stdin.close()


@pytest.mark.skipif(os.name == "nt", reason="Windows measures this in its own way")
def test_processor_ticks_move():
    idle, everything = probe._ticks()
    wait_for(lambda: probe._ticks()[1] > everything, 10)  # macOS repeats the same answer for a while
    assert everything >= idle >= 0 and probe._ticks()[0] >= idle


def test_an_unchanged_answer_is_not_a_busy_processor(monkeypatch):
    answers = iter([(100, 200), (100, 200), (175, 300)])
    monkeypatch.setattr(probe, "_ticks", lambda: next(answers))
    assert probe._busy((100, 200)) == ((175, 300), 25.0)
    monkeypatch.setattr(probe, "_ticks", lambda: (0, 0))  # some containers hide the numbers
    assert probe._busy((0, 0)) == ((0, 0), None)


def test_only_the_secret_address_answers(monitor):
    m = monitor()
    wait_for(lambda: host(m, "local")["points"], 30)
    server, url = live.serve(m)
    try:
        assert server.server_address[0] == "127.0.0.1"
        with urllib.request.urlopen(url) as answer:
            page, policy = answer.read().decode(), answer.headers["Content-Security-Policy"]
        assert "default-src 'none'" in policy and "unsafe-inline" not in policy.split("script-src")[1].split(";")[0]
        assert "runspare" in page and "{{" not in page
        assert 'id="theme"' in page and "light-dark(#f9f9f9,#0b0b0b)" in page
        assert "No runs" in urllib.request.urlopen(url + "stats").read().decode()
        stats.save({"time": time.time(), "folder": "/p", "project": "p", "command": "make <b>", "host": "new", "status": "ok", "total": 2.0, "run": 1.0}, 10)
        history = urllib.request.urlopen(url + "stats").read().decode()  # without starting again
        assert "make &lt;b&gt;" in history and "--c:var(--m1)" in history
        assert json.loads(urllib.request.urlopen(url + "data").read())["hosts"][0]["name"] == "local"
        base = url.split("/", 3)
        for path in ("", "data", "stats", "wrong/", "wrong/data", "wrong/stats"):
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen("/".join(base[:3]) + "/" + path)
            assert e.value.code == 404
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(os.name == "nt", reason="needs Unix signals")
def test_the_command_runs_until_stopped(cli, home):
    code = "import webbrowser; webbrowser.open = print; from runspare import live, config; raise SystemExit(live.show(config.load_config()))"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    process = subprocess.Popen([sys.executable, "-c", code], cwd=cli.work, env=env, stdout=subprocess.PIPE)
    assert "http://127.0.0.1:" in process.stdout.readline().decode() + process.stdout.readline().decode()
    process.send_signal(signal.SIGTERM)
    assert process.wait(15) == 0
    process.stdout.close()

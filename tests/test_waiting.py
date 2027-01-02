import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace

import pytest

from runspare import dispatch, waiting
from runspare.config import ConfigError, parse_config, state_dir
from runspare.metrics import Metrics
from runspare.scoring import too_busy
from runspare.session import Cancelled

from test_dispatch import load, setup  # noqa: F401
from test_runner import wait_for

FULL = {"local": 0.99, "a": 0.99, "b": 0.99}


@pytest.fixture
def quick(setup, monkeypatch):  # noqa: F811
    monkeypatch.setattr(waiting, "CHECK_SECONDS", 0.1)
    setup.loads = dict(FULL)
    setup.cfg = replace(setup.cfg, max_wait_minutes=10)
    return setup


def start(call):
    got = []

    def go():
        try:
            got.append(call())
        except Cancelled:
            got.append("cancelled")

    thread = threading.Thread(target=go, daemon=True)
    thread.start()
    return thread, got


def until(ready):
    end = time.monotonic() + 20
    while not ready():
        assert time.monotonic() < end
        time.sleep(0.02)


def in_line():
    return [t["command"] for t in waiting.show(time.time())]


def left_over():
    return [p.name for p in (state_dir() / "queue").iterdir() if p.suffix in (".task", ".json")]


def test_waits_until_a_machine_is_free(quick):
    thread, got = start(lambda: quick("print('hi')"))
    until(in_line)
    assert any("number 1 in line" in m and "a: processor 99% busy" in m and "starts by itself" in m for m in quick.messages)
    quick.loads = {**FULL, "b": 0.3}
    thread.join(20)
    (got,) = got
    assert (got.status, got.host) == ("ok", "b") and got.waited_seconds > 0 and "busy" in got.reasons["a"]
    assert not left_over()
    (row,) = [json.loads(x) for x in (state_dir() / "history.jsonl").read_text().splitlines()]
    assert row["total"] == got.duration_seconds


def test_a_busy_machine_must_be_free_twice(quick, monkeypatch):
    loads = iter([0.99, 0.1, 0.99, 0.1, 0.1])
    monkeypatch.setattr(dispatch, "collect_all", lambda hosts, gpu: {"local": load(0.99), "a": load(next(loads)), "b": load(0.99)})
    assert quick().host == "a" and next(loads, None) is None


def test_runs_anyway_after_the_limit(quick):
    quick.cfg = replace(quick.cfg, max_wait_minutes=0.01)
    quick.loads = {**FULL, "b": 0.905}
    got = quick()
    assert (got.status, got.host) == ("ok", "b") and got.waited_seconds >= 0.5
    assert any("starts anyway" in w for w in got.warnings) and not left_over()


def test_first_come_first_served(quick):
    threads = []
    for n in range(3):
        threads.append(start(lambda n=n: quick("import time;print(time.time_ns())", str(n))))
        until(lambda: len(in_line()) == n + 1)
    order = in_line()
    quick.loads = {**FULL, "a": 0.1}  # each task ends at once, so the next one may start
    for thread, _ in threads:
        thread.join(30)
    assert all(got[0].host == "a" for _, got in threads) and not left_over()
    rows = [json.loads(x)["command"] for x in (state_dir() / "history.jsonl").read_text().splitlines()]
    assert rows == order


def test_two_tasks_in_the_same_clock_tick_keep_their_order(monkeypatch):
    monkeypatch.setattr(waiting.time, "time_ns", lambda: 1)
    first, second = (waiting.Line({"project": "p", "command": "x"}).name for _ in range(2))
    assert first < second


def test_tasks_for_other_machines_do_not_block(quick):
    line = waiting.Line({"project": "p", "command": "gpu job"})
    nothing = lambda reasons: dispatch.choose(quick.cfg, {h: load(0.99) for h in FULL}, gpu=False, needs=(), shell="none", excluded=reasons)  # noqa: E731
    assert line.take(["a"], {}, nothing, late=False) == (None, 1)
    quick.loads = {"local": 0.9, "a": 0.1, "b": 0.3}
    got = quick()
    assert (got.host, got.waited_seconds) == ("b", 0) and "ahead in line" in got.reasons["a"]
    line.leave()
    assert quick().host == "a"


def test_tasks_started_together_spread_out(quick, tmp_path):
    quick.loads = {"local": 0.8, "a": 0.1, "b": 0.2}
    stop = tmp_path / "stop"
    code = "import os,sys,time\nwhile not os.path.exists(sys.argv[1]): time.sleep(.05)"
    first, one = start(lambda: quick(code, str(stop)))
    until(lambda: (state_dir() / "queue" / "a.start").exists())
    assert quick("print(2)").host == "b"
    stop.touch()
    first.join(20)
    assert one[0].host == "a" and quick("print(3)").host == "a"  # its end frees the machine at once


def test_the_reservation_ends_when_the_task_shows_in_the_load(quick, monkeypatch):
    monkeypatch.setattr(waiting, "SETTLE_SECONDS", 0.2)
    pick = lambda reasons: dispatch.choose(quick.cfg, {h: load(0.1) for h in FULL}, gpu=False, needs=(), shell="bash" if "bash" in quick.cfg.local.shells else "powershell", excluded=reasons)  # noqa: E731
    first, second = (waiting.Line({"project": "p", "command": "x"}) for _ in range(2))
    assert first.take(["local"], {}, pick, late=False)[0].alias == "local"
    path = state_dir() / "queue" / "local.start"
    assert not waiting._free(path)
    first.started()
    until(lambda: waiting._free(path))
    assert second.take(["local"], {}, pick, late=False)[0].alias == "local"
    second.leave()
    assert waiting._free(path)


def test_cancel_while_waiting(quick):
    cancel = threading.Event()
    thread, got = start(lambda: quick(cancel=cancel))
    until(in_line)
    cancel.set()
    thread.join(20)
    assert got == ["cancelled"] and not left_over()


def test_a_killed_task_leaves_the_line(home):
    code = ("import time; from runspare import waiting\nfrom runspare.scoring import Decision\n"
            "line = waiting.Line({'project': 'p', 'command': 'dead'}); line.take(['a'], {}, lambda r: Decision(None), False)\nprint('in', flush=True)\ntime.sleep(60)")
    process = subprocess.Popen([sys.executable, "-c", code + "\n"], env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}, stdout=subprocess.PIPE)
    process.stdout.readline()
    assert in_line() == ["dead"]
    process.kill()
    process.wait()
    process.stdout.close()
    assert len(left_over()) == 2
    until(lambda: not in_line())
    assert not left_over()


def test_a_broken_line_never_stops_a_task(quick):
    state_dir().mkdir(exist_ok=True)
    (state_dir() / "queue").write_text("not a folder")
    got = quick()
    assert got.status == "ok" and any("waiting line does not work" in w for w in got.warnings)


def test_no_waiting_when_turned_off_or_chosen_or_dry(quick):
    assert quick(host="a").host == "a"
    assert quick(dry_run=True).status == "dry_run" and any("would wait" in m for m in quick.messages)
    quick.cfg = replace(quick.cfg, max_wait_minutes=0)
    assert quick().status == "ok" and not (state_dir() / "queue").exists()


def test_busy_limits(config):
    cfg = parse_config({"version": 1, "hosts": [{"alias": "local", "local": True, "os": "linux"}]})
    assert (cfg.busy_cpu_percent, cfg.busy_memory_percent, cfg.max_wait_minutes) == (90, 85, 10)

    def reading(cpu, memory, load1=None):
        return Metrics(True, "x", cores=10, load1=load1, cpu_percent=cpu, mem_total=100, mem_available=100 - memory)

    assert too_busy(cfg, cfg.local, reading(90, 85)) is None
    assert "processor" in too_busy(cfg, cfg.local, reading(91, 0)) and "memory" in too_busy(cfg, cfg.local, reading(0, 86))
    assert too_busy(cfg, cfg.local, reading(5, 0, load1=10)) is None  # the task has ended, only the average is still high
    assert too_busy(cfg, cfg.local, reading(None, 0, load1=10)) and too_busy(cfg, cfg.local, Metrics(False, "x")) is None
    for wrong in ({"busy_cpu_percent": 0}, {"busy_memory_percent": 101}, {"max_wait_minutes": -1}):
        with pytest.raises(ConfigError):
            config(top=wrong)

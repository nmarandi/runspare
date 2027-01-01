import json
import os
import threading
import time
from dataclasses import replace
from datetime import datetime

import pytest

from runspare import dispatch, stats
from runspare.config import ConfigError
from runspare.session import Cancelled, ConnectionLost

from test_cli import cli  # noqa: F401
from test_dispatch import setup  # noqa: F401


def page(summary=None):
    s = summary or stats.summarize(rows(), time.time())
    return stats.section(s, s["hosts"].index)


def rows():
    return stats.load()


def add(keep=1000, **changes):
    row = {"time": time.time(), "folder": "/p/game", "project": "game", "command": "npm test", "host": "a", "status": "ok",
           "total": 12.0, "run": 10.0} | changes
    stats.save(row, keep)


def test_each_run_is_saved_with_both_times(setup):
    setup("import time; time.sleep(0.5)", env={"TOKEN": "hunter2"})
    setup("raise SystemExit(3)", host="local")
    first, second = rows()
    assert (first["host"], first["status"], first["project"]) == ("a", "ok", "proj")
    assert 0.5 <= first["run"] < first["total"]
    assert "time.sleep" in first["command"] and "hunter2" not in json.dumps(first)
    assert (second["host"], second["status"]) == ("local", "command_failed") and second["run"] > 0


def test_what_never_ran_is_not_saved(setup):
    setup(dry_run=True)
    setup(needs=("tpu",))
    assert rows() == []


def test_lost_and_cancelled_runs_keep_their_time(setup, monkeypatch):
    def lost(*args, on_command, **kw):
        on_command(True)
        time.sleep(0.2)
        raise ConnectionLost("gone")

    monkeypatch.setattr(dispatch, "run_remote", lost)
    setup()
    cancel = threading.Event()
    threading.Timer(1, cancel.set).start()
    with pytest.raises(Cancelled):
        setup("import time; time.sleep(30)", host="local", cancel=cancel)
    assert [r["status"] for r in rows()] == ["connection_lost", "cancelled"]
    assert all(0.1 <= r["run"] < 20 for r in rows())  # Windows may end a sleep slightly early


def test_saving_can_be_turned_off(setup, config):
    assert config().history_runs == 10_000 and config(top={"history_runs": 0}).history_runs == 0
    with pytest.raises(ConfigError):
        config(top={"history_runs": -1})
    setup.cfg = replace(setup.cfg, history_runs=0)
    assert setup().status == "ok" and not stats.history_file().exists()


def test_a_run_never_fails_because_of_the_history(setup):
    stats.history_file().mkdir(parents=True)  # cannot be written
    got = setup()
    assert got.status == "ok" and any("history" in w for w in got.warnings)


def test_many_at_once_and_broken_lines():
    threads = [threading.Thread(target=add, kwargs={"command": f"job {i}"}) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    with open(stats.history_file(), "ab") as f:
        f.write(b'{"half": \n[1]\n{"time": "x"}\n\xff\n')
    add(command="last")
    assert len(rows()) == 21 and rows()[-1]["command"] == "last"
    if os.name != "nt":
        assert stats.history_file().stat().st_mode & 0o077 == 0


def test_only_the_chosen_number_of_runs_is_kept(setup):
    for i in range(6):
        add(command=f"job {i}")
    setup.cfg = replace(setup.cfg, history_runs=3)
    setup()
    assert [r["command"] for r in rows()[:2]] == ["job 4", "job 5"] and len(rows()) == 3


def test_summary_counts():
    add(run=10.0), add(run=30.0), add(run=20.0), add(run=1.0, status="command_failed")
    add(host="local", run=50.0), add(time=time.time() - 40 * 86400, run=9999.0)
    got = stats.summarize(rows(), time.time())
    assert (got["runs"], got["failed"], got["seconds"]) == (5, 1, 111.0)
    assert [(m["host"], m["runs"], m["seconds"]) for m in got["machines"]] == [("a", 4, 61.0), ("local", 1, 50.0)]
    first = got["tasks"][0]
    assert (first["host"], first["runs"], first["typical"], first["longest"], first["failed"]) == ("a", 4, 20.0, 30.0, 1)
    assert got["tasks"][1]["host"] == "local"


def test_machines_keep_their_color_and_days_add_up():
    add(host="old", time=time.time() - 60 * 86400), add(host="a", run=5.0), add(host="a", run=6.0), add(host="b", time=time.time() + 5 * 86400)
    got = stats.summarize(rows(), time.time())
    assert got["hosts"] == ["old", "a", "b"] and len(got["days"]) == stats.DAYS
    assert got["days"][-1]["hosts"] == {"a": 11.0} and not any(d["hosts"] for d in got["days"][:-1])
    assert "--c:var(--m1)" in page(got)


def test_the_clock_spreads_a_run_over_midnight():
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    add(time=midnight - 600, run=1800.0)
    slots = stats.summarize(rows(), time.time())["clock"]["a"]
    assert (slots[95], slots[0], slots[1], sum(slots)) == (600, 900, 300, 1800)


def test_faster_needs_enough_runs():
    for _ in range(3):
        add(total=10.0), add(host="local", total=25.0)
    html = page()
    assert html.count("2.5x faster") == 2  # in the list and as the best win
    add(command="once", total=1.0), add(command="once", host="local", total=9.0)
    assert page().count("x faster") == 2


@pytest.mark.parametrize("machines", [1, 10])
def test_the_page_works_for_few_and_many_machines(machines):
    for i in range(machines):
        add(host=f"m{i}", run=0.0, status="cancelled")
    html = page()
    assert all(f"m{i}</span>" in html for i in range(machines)) and "x faster" not in html


def test_the_page_shows_commands_as_text_only():
    add(command="echo '<script>alert(1)</script>' && \x1b[31m ls", project="<img src=x>", host="<img>")
    html = page()
    assert "<script" not in html and "<img" not in html and "\x1b" not in html
    assert "&lt;script&gt;" in html


@pytest.mark.parametrize("seconds, text", [(0.4, "0.4 s"), (9.96, "10 s"), (59.7, "1m 00s"), (130, "2m 10s"), (17400, "4h 50m")])
def test_durations(seconds, text):
    assert stats.duration(seconds) == text


def test_the_command(cli):
    got = cli("stats")
    assert got.returncode == 0 and b"No runs" in got.stdout
    assert cli("-c", "echo hi").returncode == 0
    got = cli("stats")
    assert got.returncode == 0 and b"echo hi" in got.stdout and b"1 run" in got.stdout


def name_session(home, session, *titles):
    folder = home / ".claude" / "projects" / "-p-game"
    folder.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"type": "custom-title", "customTitle": t}) for t in titles]
    (folder / f"{session}.jsonl").write_text("\n".join(["x" * 300_000, *lines, '{"type": "user", "text": "custom-title"}', '{"cut']))


def test_a_run_knows_its_session(setup, home, monkeypatch):
    setup()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "11112222-aa")
    setup(host="local")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "../../secret")  # not an id
    monkeypatch.setenv("CODEX_THREAD_ID", "33334444-bb")
    setup()
    assert [(r["agent"], r["session"]) for r in rows()] == [("", ""), ("Claude Code", "11112222-aa"), ("Codex", "33334444-bb")]
    html = page()
    assert "Claude Code 11112222" in html and "Codex 33334444" in html and "No session" in html
    name_session(home, "11112222-aa", "old name", "Fix the <img> tag")
    html = page()
    assert "Fix the &lt;img&gt; tag" in html and "old name" not in html and "Claude Code 11112222" not in html


def test_sessions_are_added_up(home):
    add(session="s1", agent="Claude Code", time=time.time() - 50)
    add(session="s2", agent="Claude Code", time=time.time() - 40)
    add(session="s1", agent="Claude Code", time=time.time() - 30, host="b", project="web", status="timeout", run=5.0)
    add(session=7)  # damaged
    last, first, second = stats.summarize(rows(), time.time())["sessions"]
    assert (last["session"], last["runs"]) == ("", 1)
    assert (first["session"], first["runs"], first["failed"], first["machines"], first["projects"]) == ("s1", 2, 1, {"a": 10.0, "b": 5.0}, ["web", "game"])
    assert second["session"] == "s2"


def test_a_saved_id_cannot_reach_other_files(home):
    (home / ".claude" / "projects" / "p").mkdir(parents=True)
    (home / ".claude" / "secret.jsonl").write_text('{"type": "custom-title", "customTitle": "secret"}')
    add(session="../../secret", agent="Claude Code")
    assert ">secret<" not in page()

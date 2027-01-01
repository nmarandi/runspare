"""One test for each problem found in the first full review."""

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time

import pytest

from smart_run import dispatch, files, session
from smart_run.config import Project
from smart_run.dispatch import Request, run
from smart_run.files import list_files
from smart_run.runner import run_process
from smart_run.session import StartFailure

from conftest import OS
from test_cli import cli  # noqa: F401
from test_dispatch import setup  # noqa: F401
from test_mcp import ask  # noqa: F401
from test_runner import PY, SHELL, grandchild, py, remote, still_growing, wait_for  # noqa: F401
from test_shells import SHELLS
from test_sync import git, project  # noqa: F401

CHATTY = "import subprocess,sys\nsubprocess.Popen([sys.executable,'-c','import time\\nfor i in range(150): print(i,flush=True); time.sleep(.1)'])\nsys.exit(3)"


def test_chatty_background_process_does_not_hang_the_run():
    start = time.monotonic()
    assert run_process([PY, "-c", CHATTY], None, None, None, lambda n, d: None) == (3, False)
    assert time.monotonic() - start < 9


def test_chatty_background_process_can_be_cancelled():
    start = time.monotonic()
    run_process([PY, "-c", CHATTY], None, None, None, lambda n, d: None, lambda: time.monotonic() - start > 2)
    assert time.monotonic() - start < 4.5


def test_undelivered_file_is_asked_for_again(remote):
    asked = []

    def sync(deliver, mtime):
        def go(s, hello):
            s.send("M", [["a", 2, mtime, False, None]])
            asked.append(json.loads(s.receive("W")[1]))
            if deliver:
                s.send("f", {"i": 0}), s.send("d", b"v1"), s.send("e", {"ok": True})
            s.send("z")

        return go

    for args in ((True, 10**18), (False, 2 * 10**18), (False, 2 * 10**18)):
        remote(py("1"), sync=sync(*args), mode="files")
    assert asked == [[0], [0], [0]]


def test_ignored_files_stay_when_the_project_is_part_of_a_repository(tmp_path):
    (tmp_path / "pkg" / "dist").mkdir(parents=True)
    git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_text(".env\ndist/\n")
    for name in (".env", "dist/o.js", "main.js", ".smart-run.json"):
        (tmp_path / "pkg" / name).write_text("{}")
    got, warnings = list_files(tmp_path / "pkg", Project(), OS)
    assert sorted(e.path for e in got) == [".smart-run.json", "main.js"]
    assert any(".env" in w for w in warnings)


def test_project_inside_an_ignored_folder_is_still_sent(tmp_path):
    (tmp_path / "scratch" / "p").mkdir(parents=True)
    git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_text("scratch/\n")
    (tmp_path / "scratch" / "p" / "main.js").write_text("")
    assert [e.path for e in list_files(tmp_path / "scratch" / "p", Project(), OS)[0]] == ["main.js"]


def test_git_mode_refuses_part_of_a_repository(project):
    git(project, "init", "-q")
    git(project, "add", "-A")
    git(project, "commit", "-qm", "1")
    with pytest.raises(files.ConfigError, match="whole"):
        files.clean_commit(project / "sub")


def test_nested_repository_is_reported(project):
    git(project, "init", "-q")
    git(project / "sub", "init", "-q")
    git(project / "sub", "add", "-A")
    git(project / "sub", "commit", "-qm", "1")
    assert any("sub" in w for w in list_files(project, Project(), OS)[1])


def test_pull_refuses_files_that_were_not_requested(setup):
    class Evil:
        frames = [("f", b'{"i": 1}'), ("d", b"#!/bin/sh"), ("e", b'{"ok": true}'), ("z", b"")]

        def send(self, kind, payload=b""):
            pass

        def receive(self, *kinds):
            return self.frames.pop(0)

    puller = dispatch.Puller(setup.root, ["dist"], "w")
    with pytest.raises(Exception, match="not asked for"):
        puller(Evil(), {"files": [["dist/ok", 1, 1, False], [".git/hooks/pre-commit", 9, 1, True]], "missing": [], "links": 0})
    assert not (setup.root / ".git").exists()


def test_missing_ssh_falls_back(setup, monkeypatch):
    monkeypatch.setattr(session, "ssh_argv", lambda host: ["/no/such/ssh"])
    assert setup().host == "local"
    assert setup(host="a").status == "dispatcher_error"


def test_garbage_from_the_other_side(setup, monkeypatch):
    for kind, payload in (("H", b"garbage"), ("H", b"{}"), ("H", b"[]")):
        code = f"import sys,struct;p={payload!r};sys.stdout.buffer.write(struct.pack('>cI',{kind.encode()!r},len(p))+p);sys.stdout.flush();sys.stdin.read()"
        monkeypatch.setattr(session, "ssh_argv", lambda host, code=code: [PY, "-c", code])
        assert setup().host == "local"


def test_unexpected_errors_are_not_mistaken_for_the_command(cli):
    got = cli("--log", "no/such/folder/x", PY, "-c", "1")
    assert got.returncode == 125 and b"Traceback" not in got.stderr and b"[smart-run] error" in got.stderr


def test_log_is_kept_when_nothing_ran(cli):
    log = cli.work / "l.txt"
    log.write_text("old")
    cli("--log", "l.txt", "--dry-run", "ls")
    cli("--log", "l.txt", "--needs", "tpu", "ls")
    assert log.read_text() == "old"
    cli("--log", "l.txt", PY, "-c", "print('new')")
    assert log.read_text().strip() == "new"
    cli("--log", "l.txt", PY, "-c", "1")
    assert log.read_text() == ""


@pytest.mark.skipif(os.name == "nt", reason="Windows ends the whole job instead")
@pytest.mark.parametrize("name", ["SIGHUP", "SIGTERM"])
@pytest.mark.parametrize("mcp", [False, True])
def test_signals_stop_the_command(cli, ask, tmp_path, name, mcp):
    from test_mcp import Talk, command

    file = tmp_path / "grow"
    if mcp:
        talk = Talk(ask.env)
        process = talk.process
        talk.send("tools/call", {"name": "run_on_best_host", "arguments": {"command": command(*grandchild(file)[2:]), "cwd": str(tmp_path), "shell": SHELL}})
    else:
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
        process = subprocess.Popen([PY, "-m", "smart_run.cli", *grandchild(file)], cwd=cli.work, env=env)
    wait_for(file)
    process.send_signal(getattr(signal, name))
    process.wait(20)
    assert not still_growing(file)


@pytest.mark.skipif("powershell" not in SHELLS, reason="needs PowerShell")
def test_powershell_keyword_is_not_a_missing_program(remote):
    assert remote(command="if ($true) { exit 4 }", program="if", shell="powershell", shell_path="powershell").exit_code == 4


@pytest.mark.skipif(os.name != "nt", reason="Windows exit codes")
def test_windows_crash_code(cli):
    got = cli("--shell", "powershell", PY, "-c", "import ctypes;ctypes.windll.kernel32.ExitProcess(ctypes.c_uint(0xC0000005))")
    assert got.returncode == 0xC0000005 and b"Traceback" not in got.stderr


def test_local_that_cannot_start_goes_elsewhere(setup, config, tmp_path):
    setup.loads = {"local": 0.1, "a": 0.5, "b": 0.9}
    common = {"os": OS, "sync": "builtin"}
    setup.cfg = config(local={**common, "shells": {SHELL: "/no/shell"}}, a={**common, "shells": SHELLS, "workspace_root": str(tmp_path / "a")})
    got = setup(shell=SHELL)
    assert (got.status, got.host) == ("ok", "a") and "cannot start" in got.reasons["local"]


def test_setup_failure_shows_its_output(remote):
    with pytest.raises(StartFailure, match="no lockfile here"):
        remote(py("1"), setup="echo no lockfile here; exit 3")


def test_mcp_keeps_output_after_a_lost_connection(monkeypatch, tmp_path, config):
    from smart_run import mcp_server
    from smart_run.dispatch import Result

    def lost(cfg, request, output, message, cancel):
        output("stdout", b"partial")
        return Result(status="connection_lost", error="gone")

    monkeypatch.setattr(mcp_server, "run", lost)
    monkeypatch.setattr(mcp_server, "load_config", config)
    got = mcp_server._work(threading.Event(), None, "x", str(tmp_path), False, [], "auto", 5, False, [], None, {})
    assert got["stdout"] == "partial"


def test_no_sync_starts_without_earlier_files(setup):
    setup(host="a")
    setup("import os;print(os.listdir())", host="a", sync="none")
    assert setup.out["stdout"].strip() == b"[]"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_workspace_is_private(remote):
    remote(py("1"))
    assert remote.root.parent.stat().st_mode & 0o077 == 0


@pytest.mark.skipif(not shutil.which("rsync") or os.name == "nt", reason="needs rsync")
def test_rsync_comment_names(tmp_path):
    source, target = tmp_path / "s", tmp_path / "t"
    source.mkdir(), target.mkdir()
    for name in ("#x", ";y", "z"):
        (source / name).write_text(name)
    names = tmp_path / "names"
    names.write_bytes(dispatch.rsync_list(["#x", ";y", "z"]))
    subprocess.run(["rsync", "-ltpz", "--from0", f"--files-from={names}", f"{source}/", f"{target}/"], check=True)
    assert len(list(target.iterdir())) == 3

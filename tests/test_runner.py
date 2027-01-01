import os
import sys
import threading
import time

import pytest

from smart_run import runner, session
from smart_run.runner import FileLock, RunnerError, check_rel, safe_join
from smart_run.session import BOOTSTRAP, Cancelled, ConnectionLost, StartFailure, run_remote
from smart_run.shells import join_words

from test_shells import SHELLS

SHELL = next(iter(SHELLS))
PY = sys.executable


@pytest.fixture
def remote(tmp_path, monkeypatch):
    """Run the real runner as a local process, in place of SSH."""
    monkeypatch.setattr(session, "ssh_argv", lambda host: [sys._base_executable, "-c", BOOTSTRAP])

    def go(words=None, command=None, cancel=None, on_output=None, sync=lambda s, d: None, pull=None, **request):
        out = {"stdout": b"", "stderr": b""}

        def collect(name, data):
            out[name] += data
            if on_output:
                on_output(name, data)

        full = {"workspace_root": str(tmp_path / "ws"), "name": "p-1", "inner": "p", "path": None, "subdir": "", "mode": "none",
                "shell": SHELL, "shell_path": SHELLS[SHELL], "command": command or join_words(words, SHELL), "program": None,
                "env": {}, "path_prepend": [], "timeout": 60, "setup": None, "setup_inputs": [], "pull": [], **request}
        messages = []
        outcome = run_remote(None, full, sync=sync, pull=pull, on_output=collect, on_message=messages.append, cancel=cancel or threading.Event())
        outcome.out, outcome.messages = out, messages
        return outcome

    go.root = tmp_path / "ws" / "p-1" / "p"
    return go


def py(code, *args):
    return [PY, "-c", code, *args]


def still_growing(path, seconds=1.0):
    size = path.stat().st_size
    time.sleep(seconds)
    return path.stat().st_size != size


def grandchild(path):
    """A command whose child process appends to path for ever."""
    child = "import sys,time\nwhile 1: open(sys.argv[1],'a').write('x'); time.sleep(.05)"
    return py("import subprocess,sys; subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]]).wait()", child, str(path))


def wait_for(path):
    end = time.monotonic() + 20
    while not path.exists():
        assert time.monotonic() < end
        time.sleep(0.05)


def test_output_and_exit_code(remote):
    code = "import sys;sys.stdout.buffer.write(bytes(range(256)));sys.stderr.write('err');sys.exit(7)"
    got = remote(py(code))
    assert (got.exit_code, got.timed_out) == (7, False)
    assert got.out == {"stdout": bytes(range(256)), "stderr": b"err"}


def test_large_output(remote):
    got = remote(py("import sys\nfor i in range(300): sys.stdout.buffer.write(b'%07d\\n' % i * 1024)"))
    assert len(got.out["stdout"]) == 300 * 8 * 1024


def test_runs_in_the_workspace_with_env(remote, tmp_path):
    got = remote(py("import os;print(os.getcwd());print(os.environ['A_B']);print(os.environ['PATH'].split(os.pathsep)[0])"),
                 env={"A_B": "x y"}, path_prepend=[str(tmp_path)], subdir="sub")
    lines = got.out["stdout"].decode().splitlines()
    assert os.path.samefile(lines[0], remote.root / "sub")
    assert lines[1] == "x y"


def test_busy(remote, tmp_path):
    (tmp_path / "ws" / "p-1").mkdir(parents=True)
    lock = FileLock(tmp_path / "ws" / "p-1" / "lock")
    with pytest.raises(StartFailure, match="busy"):
        remote(py("1"))
    lock.release()
    assert remote(py("1")).exit_code == 0


def test_missing_program_fails_before_start(remote):
    with pytest.raises(StartFailure, match="program not found: nosuchprog"):
        remote(command="nosuchprog --x", program="nosuchprog")


def test_shell_builtin_counts_as_a_program(remote):
    assert remote(command="cd . ; exit 4", program="cd").exit_code == 4


def test_missing_shell_fails_before_start(remote):
    with pytest.raises(StartFailure):
        remote(py("1"), shell_path="/no/such/shell")


def test_missing_folder_fails_before_start(remote, tmp_path):
    with pytest.raises(StartFailure, match="does not exist"):
        remote(py("1"), path=str(tmp_path / "gone"))


def test_timeout_kills_the_whole_tree(remote, tmp_path):
    file = tmp_path / "grow"
    got = remote(grandchild(file), timeout=8)
    assert got.timed_out
    assert not still_growing(file)


def test_cancel_kills_the_whole_tree(remote, tmp_path):
    file, cancel = tmp_path / "grow", threading.Event()
    threading.Thread(target=lambda: (wait_for(file), cancel.set()), daemon=True).start()
    with pytest.raises(Cancelled):
        remote(grandchild(file), cancel=cancel)
    assert not still_growing(file)


def test_background_child_does_not_block(remote):
    code = "import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(25)']); print('done')"
    start = time.monotonic()
    got = remote(py(code))
    assert got.exit_code == 0 and got.out["stdout"].strip() == b"done"
    assert time.monotonic() - start < 15


def test_loss_before_go_is_safe_to_retry(remote):
    def die(session_, folder):
        session_.process.kill()
        session_.process.wait()

    with pytest.raises(StartFailure):
        remote(py("1"), sync=die)


def test_loss_after_start_is_not(remote, monkeypatch):
    holder = []
    real = session.Session
    monkeypatch.setattr(session, "Session", lambda *a: holder.append(real(*a)) or holder[0])
    with pytest.raises(ConnectionLost):
        remote(py("import time;print('up',flush=True);time.sleep(30)"), on_output=lambda n, d: holder[0].process.kill())


def test_silence_stops_the_command(remote, tmp_path, monkeypatch):
    """The network died without closing: no heartbeat arrives, and stdin stays open."""
    source = tmp_path / "runner_quick.py"
    text = open(runner.__file__, encoding="utf-8").read()
    source.write_text(text.replace("SILENCE_SECONDS = 120", "SILENCE_SECONDS = 6"), encoding="utf-8")
    monkeypatch.setattr(runner, "__file__", str(source))
    file = tmp_path / "grow"
    with pytest.raises(ConnectionLost):
        remote(grandchild(file))
    assert not still_growing(file)


def test_heartbeats_keep_a_quiet_command_alive(remote, tmp_path, monkeypatch):
    source = tmp_path / "runner_quick.py"
    text = open(runner.__file__, encoding="utf-8").read()
    source.write_text(text.replace("SILENCE_SECONDS = 120", "SILENCE_SECONDS = 6"), encoding="utf-8")
    monkeypatch.setattr(runner, "__file__", str(source))
    monkeypatch.setattr(session, "HEARTBEAT_SECONDS", 0.5)
    assert remote(py("import time;time.sleep(9)")).exit_code == 0


def test_login_that_prints_text_is_explained(remote, monkeypatch):
    monkeypatch.setattr(session, "ssh_argv", lambda host: [PY, "-c", "print('Welcome to my machine, have fun')"])
    with pytest.raises(StartFailure, match="login print text"):
        remote(py("1"))


def test_ssh_error_text_is_shown(remote, monkeypatch):
    monkeypatch.setattr(session, "ssh_argv", lambda host: [PY, "-c", "import sys;sys.exit('Permission denied (publickey).')"])
    with pytest.raises(StartFailure, match="Permission denied"):
        remote(py("1"))


@pytest.mark.parametrize("path", ["", "/a", "a//b", "../a", "a/../b", "a/.", "a\0b"])
def test_bad_paths_everywhere(path):
    for windows in (True, False):
        with pytest.raises(RunnerError):
            check_rel(path, windows)


@pytest.mark.parametrize("path", ["C:/x", "a\\b", "a:stream", "NUL", "x/con.txt", "COM1", "a ", "a.", "a?b", "a\nb"])
def test_bad_windows_paths(path):
    with pytest.raises(RunnerError):
        check_rel(path, True)
    assert check_rel("console/nullable.txt", True)


def test_path_through_an_outside_link(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir(), outside.mkdir()
    try:
        (root / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        import _winapi

        _winapi.CreateJunction(str(outside), str(root / "link"))
    with pytest.raises(RunnerError, match="link"):
        safe_join(root, "link/file")
    assert safe_join(root, "new/file") == root / "new" / "file"


def test_runner_and_probe_need_only_old_python():
    import ast

    for name in ("runner.py", "probe.py"):
        text = open(os.path.join(os.path.dirname(runner.__file__), name), encoding="utf-8").read()
        tree = ast.parse(text, feature_version=(3, 9))
        modules = {n.module if isinstance(n, ast.ImportFrom) else a.name for n in ast.walk(tree)
                   if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        assert {m.split(".")[0] for m in modules} <= set(sys.stdlib_module_names)

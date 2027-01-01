import json
import os
import shutil
import sys
import threading

import pytest

from smart_run import dispatch, session
from smart_run.config import ConfigError, load_project, state_dir
from smart_run.dispatch import Request, run, trust
from smart_run.metrics import Metrics
from smart_run.session import BOOTSTRAP, Cancelled, ConnectionLost

from conftest import OS
from test_runner import grandchild, still_growing, wait_for
from test_shells import SHELLS

PY = sys.executable


def load(busy):
    return Metrics(True, "glances", cores=10, load1=busy * 10, cpu_percent=busy * 100, mem_total=1000, mem_available=1000 * (1 - busy))


@pytest.fixture
def setup(config, tmp_path, monkeypatch):
    """Local is busy; hosts a and b are idle and use the real runner as a local process."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".smart-run.json").write_text("{}")
    (root / "a.txt").write_text("one")

    class Setup:
        loads = {"local": 0.9, "a": 0.1, "b": 0.2}
        offline = ()
        calls = []
        messages = []
        out = {"stdout": b"", "stderr": b""}

        def project(self, **settings):
            (root / ".smart-run.json").write_text(json.dumps(settings))

        def remote(self, host="a"):
            (found,) = [p for p in (tmp_path / host).glob("*/*") if p.is_dir()]
            return found

        def __call__(self, code="print('hi')", *args, cancel=None, **options):
            words = None if options.get("command") else [PY, "-c", code, *args]
            self.out = {"stdout": b"", "stderr": b""}

            def collect(name, data):
                self.out[name] += data

            return run(self.cfg, Request(cwd=options.pop("cwd", root), words=words, **options), collect, self.messages.append, cancel or threading.Event())

    s = Setup()
    s.root, s.calls, s.messages = root, [], []
    common = {"os": OS, "shells": SHELLS, "sync": "builtin"}  # rsync cannot reach these pretend hosts
    s.cfg = config(local=common, a={**common, "workspace_root": str(tmp_path / "a")}, b={**common, "workspace_root": str(tmp_path / "b")})

    def fake_all(hosts, gpu):
        return {h.alias: Metrics(False, "ssh_fallback", error="down") if h.alias in s.offline else load(s.loads[h.alias]) for h in hosts}

    def argv(host):
        s.calls.append(host.alias)
        return [sys._base_executable, "-c", BOOTSTRAP]

    monkeypatch.setattr(dispatch, "collect_all", fake_all)
    monkeypatch.setattr(session, "ssh_argv", argv)
    monkeypatch.setattr(dispatch, "ssh_argv", argv)
    return s


def test_runs_remotely_with_the_files(setup):
    got = setup("print(open('a.txt').read())")
    assert (got.status, got.host, got.exit_code) == ("ok", "a", 0)
    assert setup.out["stdout"].split() == [b"one"]
    assert "local=0.90 a=0.10 b=0.20 -> REMOTE (a)" in setup.messages
    assert got.scores["a"] == pytest.approx(0.1)


def test_runs_locally_when_not_worth_it(setup):
    setup.loads = {"local": 0.15, "a": 0.1, "b": 0.2}
    got = setup("import os;print(os.getcwd());raise SystemExit(5)")
    assert (got.status, got.host, got.exit_code, setup.calls) == ("command_failed", "local", 5, [])
    assert os.path.samefile(setup.out["stdout"].decode().strip(), setup.root)


def test_runs_in_the_same_subfolder(setup):
    (setup.root / "sub").mkdir()
    (setup.root / "sub" / "x").write_text("")
    setup("import os;print(os.path.basename(os.getcwd()))", cwd=setup.root / "sub")
    assert setup.out["stdout"].strip() == b"sub"


def test_environment_is_only_what_was_asked(setup, monkeypatch):
    setup("import os;print(os.environ['ONE'])", env={"ONE": "1 2"})
    assert setup.out["stdout"].strip() == b"1 2"


def test_failure_before_start_chooses_again(setup, monkeypatch):
    real = session.ssh_argv
    refuse = [PY, "-c", "import sys;sys.exit('refused')"]
    monkeypatch.setattr(session, "ssh_argv", lambda host: refuse if host.alias == "a" else real(host))
    got = setup()
    assert (got.status, got.host) == ("ok", "b")
    assert any("refused" in w for w in got.warnings) and "refused" in got.reasons["a"]


def test_choosing_again_keeps_the_margin(setup, monkeypatch):
    setup.loads = {"local": 0.5, "a": 0.1, "b": 0.45}
    monkeypatch.setattr(session, "ssh_argv", lambda host: [PY, "-c", "import sys;sys.exit('refused')"])
    assert setup().host == "local"


def test_ineligible_local_is_never_used(setup, monkeypatch, config):
    monkeypatch.setattr(session, "ssh_argv", lambda host: [PY, "-c", "import sys;sys.exit('refused')"])
    extra = {"os": OS, "shells": SHELLS, "tags": ["docker"], "sync": "builtin"}
    setup.cfg = config(local={"os": OS, "shells": SHELLS}, a=extra, b=extra)
    got = setup("open('ran','w')", needs=("docker",))
    assert (got.status, got.host, got.exit_code) == ("dispatcher_error", None, 125)
    assert set(got.reasons) == {"local", "a", "b"} and not (setup.root / "ran").exists()


def test_lost_connection_never_runs_again(setup, monkeypatch):
    calls = []

    def lost(host, *args, **kw):
        calls.append(host.alias)
        raise ConnectionLost("cable")

    monkeypatch.setattr(dispatch, "run_remote", lost)
    got = setup()
    assert (got.status, got.host, got.exit_code, calls) == ("connection_lost", "a", 125, ["a"])


def test_chosen_host_does_not_fall_back(setup, monkeypatch):
    assert setup(host="b").host == "b"
    monkeypatch.setattr(session, "ssh_argv", lambda host: [PY, "-c", "import sys;sys.exit('refused')"])
    got = setup(host="b")
    assert (got.status, got.host) == ("dispatcher_error", "b") and "refused" in got.error
    with pytest.raises(ConfigError, match="unknown host"):
        setup(host="me@evil")


def test_chosen_host_turns_missing_tags_into_a_warning(setup):
    got = setup(host="b", needs=("docker",))
    assert got.status == "ok" and any("docker" in w for w in got.warnings)


def test_all_offline_runs_locally(setup):
    setup.offline = ("a", "b")
    got = setup()
    assert (got.status, got.host) == ("ok", "local") and "down" in got.reasons["a"]


def test_same_command_twice_is_refused(setup, tmp_path):
    flag, cancel = tmp_path / "flag", threading.Event()
    first = grandchild(flag)
    results = []

    def background():
        try:
            setup(*first[2:], cancel=cancel)
        except Cancelled:
            results.append("cancelled")

    thread = threading.Thread(target=background)
    thread.start()
    wait_for(flag)
    again = setup(*first[2:])
    other = setup("print('different')")
    cancel.set()
    thread.join()
    assert again.status == "dispatcher_error" and "already running" in again.error
    assert (other.status, other.host) == ("ok", "b") and "busy" in other.reasons["a"]
    assert results == ["cancelled"] and not still_growing(flag)


def test_local_cancel_and_timeout(setup, tmp_path):
    setup.offline = ("a", "b")
    file = tmp_path / "grow"
    got = setup(*grandchild(file)[2:], timeout=8)
    assert (got.status, got.exit_code) == ("timeout", 124) and not still_growing(file)


def test_remote_timeout(setup):
    got = setup("import time;time.sleep(30)", timeout=3, pull=("out",))
    assert (got.status, got.exit_code, got.pulled_files) == ("timeout", 124, [])


def test_deny_rule_applies(setup, config):
    setup.cfg = config(top={"deny": ["rm -rf"]})
    with pytest.raises(ConfigError, match="deny"):
        setup(command="rm -rf /")


# setup step


def test_setup_runs_when_needed(setup):
    line = f'"{PY}" -c "open(\'../count\',\'a\').write(\'x\')"'.replace("\\", "/")
    if "bash" not in SHELLS:
        pytest.skip("written for bash")
    (setup.root / "lock").write_text("1")
    setup.project(setup=line, setup_inputs=["lock"])
    got = setup()
    assert got.host == "local" and "smart-run trust" in got.reasons["a"]
    trust(setup.root, load_project(setup.root))

    def count():
        assert setup().host == "a"
        return len((setup.remote().parent / "count").read_text())

    assert [count(), count()] == [1, 1]
    (setup.root / "lock").write_text("2")
    assert [count(), count()] == [2, 2]
    setup.project(setup=line + " ", setup_inputs=["lock"])
    assert setup().host == "local"


def test_failed_setup_is_tried_again_and_falls_back(setup):
    setup.project(setup="exit 3")
    trust(setup.root, load_project(setup.root))
    for _ in range(2):
        got = setup()
        assert got.host == "local" and "setup step failed with exit code 3" in got.reasons["a"]


def test_setup_is_skipped_without_sync(setup):
    setup.project(setup="exit 3", sync="none")
    assert setup().host == "a"


# pull


WRITE = "import os,sys;os.makedirs('dist/d',exist_ok=True);open('dist/d/x','w').write(sys.argv[1])"


def backups():
    return [p for p in (state_dir() / "backups").rglob("*") if p.is_file()]


def test_pull_new_and_changed(setup):
    got = setup(WRITE, "v1", pull=("dist/",))
    assert got.pulled_files == ["dist/d/x"] and (setup.root / "dist/d/x").read_text() == "v1"
    assert setup("1", pull=("dist",)).pulled_files == []
    assert setup(WRITE, "v2!", pull=("dist",)).pulled_files == ["dist/d/x"]
    assert backups() == []  # the old file was our own last pull


def test_pull_backs_up_local_work(setup):
    (setup.root / "dist").mkdir()
    (setup.root / "dist" / "d").mkdir()
    (setup.root / "dist" / "d" / "x").write_text("precious")
    setup.project(exclude=["dist"])
    assert setup(WRITE, "v1", pull=("dist",)).pulled_files == ["dist/d/x"]
    (saved,) = backups()
    assert saved.read_text() == "precious" and saved.name == "x"


def test_pull_backs_up_a_file_that_was_sent(setup):
    setup("open('a.txt','w').write('formatted')", pull=("a.txt",))
    assert (setup.root / "a.txt").read_text() == "formatted"
    assert [b.read_text() for b in backups()] == ["one"]


def test_pull_keeps_a_file_edited_during_the_run(setup, tmp_path):
    flag = tmp_path / "flag"
    code = "import sys,time,os\nopen(sys.argv[1],'w').close()\nwhile os.path.exists(sys.argv[1]): time.sleep(.05)\nopen('a.txt','w').write('remote')"

    def edit():
        wait_for(flag)
        (setup.root / "a.txt").write_text("my edit")
        flag.unlink()

    thread = threading.Thread(target=edit)
    thread.start()
    got = setup(code, str(flag), pull=("a.txt",))
    thread.join()
    assert (setup.root / "a.txt").read_text() == "my edit"
    assert got.pulled_files == [] and any("a.txt" in w for w in got.warnings)


def test_pull_after_failure_and_missing_path(setup):
    got = setup("open('report','w').write('r');raise SystemExit(1)", pull=("report", "nope"))
    assert (got.status, got.pulled_files) == ("command_failed", ["report"])
    assert any("nope" in w for w in got.warnings)


def test_pull_is_relative_to_the_current_folder(setup):
    (setup.root / "sub").mkdir()
    (setup.root / "sub" / "x").write_text("")
    got = setup("open('out','w').write('r')", cwd=setup.root / "sub", pull=("out",))
    assert got.pulled_files == ["sub/out"]


@pytest.mark.parametrize("path", ["../x", "/etc", ".", "", ".git", "a/.GIT/hooks", "./"])
def test_bad_pull_paths(setup, path):
    with pytest.raises(ConfigError, match="pull"):
        setup(pull=(path,))


def test_pull_ignores_files_nobody_asked_for(setup, tmp_path):
    class Fake:
        sent = None

        def send(self, kind, payload=b""):
            self.sent = payload

        def receive(self, *kinds):
            return "z", b""

    fake = Fake()
    puller = dispatch.Puller(setup.root, ["dist"], "w")
    listing = [[p, 1, 1, False] for p in ("dist/ok", "a.txt", "../evil", "dist/../a.txt", "dist/.git/config")]
    puller(fake, {"files": listing, "missing": [], "links": 0})
    assert fake.sent == [0]


def test_old_backups_are_pruned(setup):
    for i in range(25):
        (state_dir() / "backups" / f"2000-{i:02}").mkdir(parents=True)
    setup("open('a.txt','w').write('formatted')", pull=("a.txt",))
    left = sorted(p.name for p in (state_dir() / "backups").iterdir())
    assert len(left) == 20 and left[-1] > "2001" and left[0] == "2000-06"


# other modes


def test_synced_root(setup, config, tmp_path):
    there = tmp_path / "there"
    shutil.copytree(setup.root, there / "proj")
    extra = {"os": OS, "shells": SHELLS, "synced_roots": {str(tmp_path): str(there)}, "workspace_root": str(tmp_path / "a")}
    setup.cfg = config(local={"os": OS, "shells": SHELLS}, a=extra)
    got = setup("open('made','w')", sync="syncthing")
    assert got.host == "a" and (there / "proj" / "made").exists()
    assert any("may not have arrived" in w for w in got.warnings)
    setup.cfg = config(local={"os": OS, "shells": SHELLS}, a={**extra, "synced_roots": {}})
    assert "synced_roots" in setup(sync="syncthing").reasons["a"]


def test_git_mode_needs_clean_tree(setup):
    got = setup(sync="git")
    assert got.host == "local" and "git" in got.reasons["a"]


# dry run


def test_dry_run_changes_nothing_and_hides_values(setup, home):
    got = setup("print(1)", dry_run=True, env={"TOKEN": "s3cret"}, pull=("dist",))
    assert (got.status, got.host) == ("dry_run", "a")
    text = json.dumps(got.plan)
    assert "s3cret" not in text and "TOKEN" in text
    assert got.plan["files"] == 2 and got.plan["request"]["pull"] == ["dist"]
    assert not (home / ".smart-run").exists() and not (setup.root.parent / "a").exists()
    assert setup.out["stdout"] == b""


def test_dry_run_local(setup):
    setup.offline = ("a", "b")
    got = setup(dry_run=True)
    assert (got.status, got.host) == ("dry_run", "local") and PY.replace("\\", "") in json.dumps(got.plan).replace("\\", "")


# the real SSH and rsync command lines, with a stand-in for ssh


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a shell script")
@pytest.mark.parametrize("mode", ["builtin", "rsync", "auto"])
def test_real_command_lines(config, tmp_path, monkeypatch, mode):
    if mode == "rsync" and not shutil.which("rsync"):
        pytest.skip("rsync is not installed")
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "ssh").write_text("""#!/bin/sh
while :; do case "$1" in -T|--) shift ;; -o) shift 2 ;; -l) user=$2@; shift 2 ;; *) break ;; esac; done
[ "$user$1" = me@there ] || exit 255
shift; exec sh -c "$*"
""")
    (tools / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".smart-run.json").write_text("{}")
    for name in ("with space", "-dash", "new\nline", "*", "$(x)"):
        (root / name).write_text(name)
    (root / "tool").write_text("#!/bin/sh\necho ran")
    (root / "tool").chmod(0o755)
    (root / "link").symlink_to("tool")
    cfg = config(local={"shells": SHELLS}, there={"ssh": "me@there", "shells": SHELLS, "python": PY, "workspace_root": str(tmp_path / "ws")})
    out, messages = [], []

    def go(command, **options):
        out.clear()
        got = run(cfg, Request(cwd=root, command=command, host="there", sync=mode, **options), lambda n, d: out.append(d), messages.append, threading.Event())
        assert got.status == "ok", (got, out)
        return b"".join(out)

    assert go("./link; ls -A | wc -l").split() == [b"ran", b"9"]  # one name has two lines
    assert messages[-1] == "sent 8 of 8 files"
    (root / "*").unlink()
    (root / "-dash").write_text("changed")
    assert b"".join(go("cat ./-dash; ls -A | wc -l; echo made > made").split()) == b"changed8"  # macOS pads the number
    assert messages[-1] == "sent 1 of 7 files"
    go("cat made", pull=("made",))
    assert (root / "made").read_text() == "made\n"

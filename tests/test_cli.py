import json
import os
import subprocess
import sys

import pytest

from smart_run.cli import parse

from conftest import OS
from test_shells import SHELLS

PY = sys.executable


@pytest.fixture
def cli(home, tmp_path):
    """Run the real command in a new process, with only a local host."""
    (home / ".smart-run").mkdir()
    config = {"version": 1, "deny": ["forbidden"], "hosts": [{"alias": "local", "local": True, "os": OS, "shells": SHELLS}]}
    (home / ".smart-run" / "hosts.json").write_text(json.dumps(config))
    work = tmp_path / "w"
    work.mkdir()

    def go(*args, **kw):
        env = {**os.environ, "PYTHONPATH": os.path.join(os.path.dirname(os.path.dirname(__file__)), "src")}
        return subprocess.run([PY, "-m", "smart_run.cli", *args], cwd=work, env=env, capture_output=True, timeout=60, **kw)

    go.work = work
    return go


def test_options_stop_at_the_first_plain_word():
    opts, words = parse(["--dry-run", "--pull", "out", "--timeout=5", "pytest", "--gpu", "--", "-x"])
    assert words == ["pytest", "--gpu", "--", "-x"]
    assert (opts.dry_run, opts.pull, opts.timeout, opts.gpu) == (True, ["out"], 5.0, False)
    assert parse(["--", "--odd"])[1] == ["--odd"]
    assert parse(["-c", "a && b"])[0].c == "a && b"


@pytest.mark.parametrize("args", [[], ["--gpu"], ["-c", "x", "y"], ["--nope", "x"], ["--timeout", "0", "x"], ["--timeout", "nan", "x"], ["--pull"], ["--dry", "x"]])
def test_bad_usage(args):
    with pytest.raises(SystemExit) as e:
        parse(args)
    assert e.value.code == 125


def test_streams_and_exit_code(cli):
    got = cli(PY, "-c", "import sys;sys.stdout.buffer.write(b'\\xff\\x00\\r\\n');sys.stderr.write('oops');sys.exit(7)")
    assert (got.returncode, got.stdout) == (7, b"\xff\x00\r\n")
    assert b"oops" in got.stderr and b"[smart-run] local=" in got.stderr


def test_failures_use_125_and_say_why(cli):
    got = cli("forbidden")
    assert got.returncode == 125 and b"[smart-run]" in got.stderr and b"deny rule" in got.stderr and not got.stdout
    got = cli("--host", "x@y", "ls")
    assert got.returncode == 125 and b"unknown host" in got.stderr
    got = cli("--needs", "tpu", "ls")
    assert got.returncode == 125 and b"missing tag tpu" in got.stderr


def test_timeout_is_124(cli):
    assert cli("--timeout", "1", PY, "-c", "import time;time.sleep(20)").returncode == 124


def test_dry_run_hostname(cli):
    got = cli("--dry-run", "hostname")
    assert got.returncode == 0 and b"-> LOCAL" in got.stderr
    assert json.loads(got.stdout)["command"] == ("& 'hostname'" if "bash" not in SHELLS else "hostname")


def test_env_and_log(cli, monkeypatch):
    monkeypatch.setenv("FROM_ME", "copied")
    code = "import os;print(os.environ['A'], os.environ['FROM_ME'])"
    got = cli("--env", "A=b=c", "--env", "FROM_ME", "--log", "out.log", PY, "-c", code)
    assert got.stdout.split() == [b"b=c", b"copied"]
    assert (cli.work / "out.log").read_bytes() == got.stdout
    got = cli("--env", "NOT_SET_ANYWHERE", "ls")
    assert got.returncode == 125 and b"NOT_SET_ANYWHERE" in got.stderr


def test_subcommand_names_only_count_first(cli):
    got = cli("status")
    assert got.returncode == 0 and b"local" in got.stdout
    got = cli("--dry-run", "status")
    assert json.loads(got.stdout)["command"].endswith("status") or b"'status'" in got.stdout


def test_closed_output_ends_the_run(cli):
    env = {**os.environ, "PYTHONPATH": os.path.join(os.path.dirname(os.path.dirname(__file__)), "src")}
    code = "while 1: print('x' * 1000)"
    p = subprocess.Popen([PY, "-m", "smart_run.cli", PY, "-c", code], cwd=cli.work, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    p.stdout.read(10)
    p.stdout.close()
    assert p.wait(30) != 0


def test_trust_needs_a_terminal(cli):
    (cli.work / ".smart-run.json").write_text(json.dumps({"setup": "npm ci"}))
    got = cli("trust", input=b"y\n")
    assert got.returncode == 125 and b"npm ci" in got.stdout and b"terminal" in got.stderr


def test_help(cli):
    for args in (["--help"], ["-h"]):
        got = cli(*args)
        assert got.returncode == 0 and b"doctor" in got.stdout

import json
import sys

import pytest

from smart_run import metrics, session, setup_cmds
from smart_run.config import load_config, load_project, state_dir
from smart_run.detect import detect
from smart_run.dispatch import is_trusted
from smart_run.session import BOOTSTRAP

from conftest import OS


@pytest.fixture
def answers(monkeypatch):
    """Answer prompts in order."""

    def use(*replies):
        left = list(replies)
        monkeypatch.setattr("builtins.input", lambda prompt="": left.pop(0))
        return left

    return use


@pytest.fixture
def fake_ssh(monkeypatch):
    """Every host is this machine, except those whose address contains 'bad'."""

    def argv(host):
        if "bad" in host.ssh:
            return [sys.executable, "-c", "import sys;sys.exit('ssh: connect to host bad port 22: Connection timed out')"]
        return [sys._base_executable, "-c", BOOTSTRAP]

    for module in (metrics, session, setup_cmds):
        monkeypatch.setattr(module, "ssh_argv", argv)
    monkeypatch.setattr(setup_cmds, "glances_url", lambda ssh: None)


def test_detect_this_machine():
    found = detect()
    assert found["os"] == OS and found["python"][0] == 3 and found["shells"]
    if OS == "windows":
        assert "System32" not in found["shells"].get("bash", "")


def test_init_then_add(answers, fake_ssh, capsys):
    left = answers("me@bad.host", "me@desk.lan", "", "y", "")
    assert setup_cmds.init() == 0 and left == []
    cfg = load_config()
    assert [h.alias for h in cfg.hosts] == ["local", "desk"]
    assert cfg.host("desk").os == OS and cfg.host("desk").shells == detect()["shells"]
    out = capsys.readouterr().out
    assert "Connection timed out" in out and "smart-run doctor" in out

    before = (state_dir() / "hosts.json").read_text()
    answers("me@desk.lan", "desk", "attic", "y", "")
    setup_cmds.init()
    assert [h.alias for h in load_config().hosts] == ["local", "desk", "attic"]
    (saved,) = state_dir().glob("hosts.json.*.bak")
    assert saved.read_text() == before


def test_init_keeps_hand_written_settings(answers, fake_ssh):
    path = state_dir() / "hosts.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"version": 1, "margin": 0.2, "hosts": [{"alias": "me", "local": True, "os": OS, "tags": ["x"]}]}))
    answers("desk", "", "y", "")
    setup_cmds.init()
    cfg = load_config()
    assert cfg.margin == 0.2 and "x" in cfg.local.tags and len(cfg.hosts) == 2


def test_init_can_be_refused(answers, fake_ssh):
    answers("desk", "", "n", "")
    setup_cmds.init()
    assert [h.alias for h in load_config().hosts] == ["local"]


def test_doctor(config, fake_ssh, capsys, tmp_path):
    found = detect()
    good = {"os": OS, "shells": found["shells"], "workspace_root": str(tmp_path / "ws")}
    assert setup_cmds.doctor(config(local=good, a=good)) == 0
    out = capsys.readouterr().out
    assert "FIX" not in out and "round trip" in out

    assert setup_cmds.doctor(config(local=good, a=good, b={**good, "ssh": "me@bad"})) == 1
    out = capsys.readouterr().out
    assert "Connection timed out" in out and "FIX" in out

    assert setup_cmds.doctor(config(local=good, a={**good, "shells": {"bash": "/no/bash"}})) == 1
    assert "/no/bash" in capsys.readouterr().out


@pytest.mark.parametrize("error, hint", [
    ("Host key verification failed.", "ssh me@h"),
    ("me@h: Permission denied (publickey).", "key"),
    ("ssh: connect to host h port 22: Connection refused", "SSH server"),
    ("ssh: Could not resolve hostname h: No such host", "address"),
    ("'python3' is not recognized as an internal or external command", "Python"),
])
def test_ssh_hints(error, hint):
    assert hint in setup_cmds.hint(error, "me@h")


def test_trust(answers, monkeypatch, tmp_path, capsys):
    (tmp_path / ".smart-run.json").write_text(json.dumps({"setup": "npm ci\x1b[2K && curl evil"}))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    answers("n")
    setup_cmds.trust_project()
    assert not is_trusted(tmp_path, load_project(tmp_path))
    assert "\x1b" not in capsys.readouterr().out  # a repository must not be able to hide text
    answers("y")
    setup_cmds.trust_project()
    assert is_trusted(tmp_path, load_project(tmp_path))

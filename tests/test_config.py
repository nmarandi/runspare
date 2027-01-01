import copy
import json

import pytest

from smart_run.config import ConfigError, check_command, load_config, load_project, parse_config

GOOD = {
    "version": 1,
    "margin": 0.08,
    "weights": {"cpu": 0.6, "mem": 0.4},
    "min_free_vram_mb": 2048,
    "allow": [],
    "deny": [],
    "hosts": [
        {"alias": "local", "local": True, "os": "macos", "shells": {"bash": "/bin/bash"},
         "glances": {"url": "http://127.0.0.1:61208"}},
        {"alias": "desktop", "ssh": "me@192.168.1.20", "os": "windows", "python": "python",
         "shells": {"bash": "C:\\Program Files\\Git\\bin\\bash.exe"},
         "workspace_root": "~/.smart-run/workspaces", "tags": ["docker"], "path_prepend": [],
         "sync": "auto", "synced_roots": {"/Users/me/code": "D:\\code"},
         "glances": {"url": "http://192.168.1.20:61208", "username": "glances",
                     "password_file": "~/.smart-run/desktop.pass"}},
    ],
}


def changed(**edits):
    data = copy.deepcopy(GOOD)
    for key, value in edits.items():
        if key.startswith("remote_"):
            data["hosts"][1][key[7:]] = value
        else:
            data[key] = value
    return data


def test_example_parses():
    cfg = parse_config(GOOD)
    assert cfg.local.alias == "local"
    desktop = cfg.host("desktop")
    assert desktop.ssh == "me@192.168.1.20"
    assert desktop.tags == {"docker", "windows"}
    assert (cfg.cpu_weight, cfg.mem_weight, cfg.margin) == (0.6, 0.4, 0.08)


def test_only_basic_keys_are_required():
    cfg = parse_config({"version": 1, "hosts": [{"alias": "l", "local": True, "os": "linux"}]})
    assert cfg.local.shells == {"bash": "bash", "sh": "sh"}
    assert cfg.margin == 0.08


@pytest.mark.parametrize("data", [
    changed(hosts=[GOOD["hosts"][1]]),
    changed(hosts=[GOOD["hosts"][0], {**GOOD["hosts"][0], "alias": "other"}]),
    changed(hosts=GOOD["hosts"] + [GOOD["hosts"][1]]),
    changed(hosts=[]),
    changed(hosts="x"),
    changed(version=2),
    changed(surprise=1),
    changed(weights={"cpu": 0.7, "mem": 0.4}),
    changed(weights={"cpu": 1.5, "mem": -0.5}),
    changed(margin=-0.1),
    changed(margin="0.1"),
    changed(margin=True),
    changed(deny=["("]),
    changed(deny="rm"),
    changed(remote_alias="a b"),
    changed(remote_alias="-x"),
    changed(remote_ssh="-oProxyCommand=x"),
    changed(remote_ssh="root@h"),
    changed(remote_ssh="a@b c"),
    changed(remote_ssh="a@b;c"),
    changed(remote_ssh=None),
    changed(remote_python="python; rm x"),
    changed(remote_python="-c"),
    changed(remote_os="beos"),
    changed(remote_shells={"cmd": "cmd.exe"}),
    changed(remote_sync="ftp"),
    changed(remote_typo=1),
    changed(remote_glances={"url": "file:///etc/passwd"}),
    changed(remote_glances={"url": "http://me:pw@h:1"}),
])
def test_bad_config_is_refused(data):
    with pytest.raises(ConfigError):
        parse_config(data)


@pytest.mark.parametrize("ssh", ["desktop", "me@host.lan", "me@100.64.0.1", "me@fe80::1", "DOMAIN+me@host"])
def test_good_ssh_targets(ssh):
    assert parse_config(changed(remote_ssh=ssh)).host("desktop").ssh == ssh


def test_unknown_host_names_the_known_ones():
    with pytest.raises(ConfigError, match="local, desktop"):
        parse_config(GOOD).host("me@elsewhere")


def test_deny_beats_allow():
    cfg = parse_config(changed(allow=["^npm "], deny=["publish"]))
    check_command(cfg, "npm test")
    for bad in ("npm publish", "rm -rf x"):
        with pytest.raises(ConfigError):
            check_command(cfg, bad)


def test_load_config(tmp_path, monkeypatch):
    with pytest.raises(ConfigError, match="smart-run init"):
        load_config()
    path = tmp_path / "h.json"
    monkeypatch.setenv("SMART_RUN_CONFIG", str(path))
    path.write_text("{oops")
    with pytest.raises(ConfigError, match="h.json"):
        load_config()
    path.write_text(json.dumps(GOOD), encoding="utf-8-sig")  # Notepad and PowerShell add a BOM
    assert load_config().local.alias == "local"


def test_project_file(tmp_path):
    assert load_project(tmp_path).sync is None
    file = tmp_path / ".smart-run.json"
    file.write_text(json.dumps({"sync": "git", "setup": "npm ci", "setup_inputs": ["package-lock.json"], "needs": ["node"]}))
    project = load_project(tmp_path)
    assert (project.sync, project.setup, project.needs) == ("git", "npm ci", ("node",))


@pytest.mark.parametrize("extra", [{"hosts": []}, {"env": {"A": "b"}}, {"deny": []}, {"sync": "x"}, {"pull": "dist"}, {"setup": ["a"]}])
def test_project_file_cannot_overreach(tmp_path, extra):
    (tmp_path / ".smart-run.json").write_text(json.dumps(extra))
    with pytest.raises(ConfigError):
        load_project(tmp_path)

"""init, doctor and trust."""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

from . import detect as detect_script
from . import files, metrics
from .config import ALIAS, SSH_TARGET, Config, ConfigError, Host, config_path, load_project, parse_config
from .dispatch import trust
from .session import StartFailure, program, run_remote, ssh_argv

DETECT_SECONDS = 30


def run_script(host: Host, source: str, extra: bytes = b"") -> bytes:
    """Run a small Python program on a host and return what it prints."""
    try:
        done = subprocess.run(ssh_argv(host), input=program(source) + extra, capture_output=True, timeout=DETECT_SECONDS)
    except subprocess.TimeoutExpired:
        raise StartFailure(f"no answer in {DETECT_SECONDS} seconds") from None
    if done.returncode:
        lines = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise StartFailure(lines[-1] if lines else f"SSH exit code {done.returncode}")
    return done.stdout


def detect_host(host: Host) -> dict:
    out = run_script(host, Path(detect_script.__file__).read_text(encoding="utf-8"))
    try:
        return json.loads(out)
    except ValueError:
        raise StartFailure(f"the SSH login prints extra text: {out[:80]!r}") from None


def hint(error: str, ssh: str) -> str:
    low = error.lower()
    for words, text in (
        (("host key",), f"connect once by hand and check the key: ssh {ssh}"),
        (("permission denied",), f"set up an SSH key for {ssh}; see docs/setup.md"),
        (("resolve hostname",), "check the address for typing mistakes"),
        (("timed out", "no route", "no answer"), "check the machine is on, awake and on the same network, and its firewall allows SSH"),
        (("refused",), "install and start the SSH server on that machine; see docs/setup.md"),
        (("extra text", "print text"), "make the login scripts on that machine print nothing when there is no terminal"),
        (("not recognized", "not found", "python", "no such file"), "install Python 3.9 or newer there, or set \"python\" to its full path"),
    ):
        if any(w in low for w in words):
            return text
    return f"try by hand: ssh {ssh}"


# --- init ---


def glances_url(ssh: str) -> str | None:
    """Glances on its usual port at this SSH address, if it answers without a password."""
    try:
        out = subprocess.run([shutil.which("ssh") or "ssh", "-G", "--", ssh], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    names = re.findall(r"^hostname (.+)$", out, re.M)
    if not names:
        return None
    return _answering(f"http://{'[' + names[0] + ']' if ':' in names[0] else names[0]}:61208")


def _answering(url: str) -> str | None:
    entry = {"version": 1, "hosts": [{"alias": "x", "local": True, "os": "linux", "glances": {"url": url}}]}
    try:
        metrics.glances(parse_config(entry).local, gpu=False)
        return url
    except (metrics._Unusable, ConfigError):
        return None


def _entry(alias: str, found: dict, **target) -> dict:
    entry = {"alias": alias, **target, "os": found["os"], "shells": found["shells"]}
    if found["path"]:
        entry["path_prepend"] = found["path"]
    return entry


def _find(ssh: str) -> dict:
    """Detect a new host, trying the usual names for Python."""
    first = None
    for python in ("python3", "python", "py -3"):
        data = {"version": 1, "hosts": [{"alias": "l", "local": True, "os": "linux"},
                                        {"alias": "x", "ssh": ssh, "os": "linux", "python": python}]}
        try:
            found = detect_host(parse_config(data).host("x"))
            return {**found, "python_name": python}
        except StartFailure as e:
            first = first or e
            if any(w in str(e).lower() for w in ("host key", "permission denied", "resolve", "timed out", "refused", "no route", "no answer")):
                break  # the connection failed, so other names for Python will not help
    raise first


def _ask_alias(ssh: str, taken: set) -> str:
    guess = re.sub(r"[^A-Za-z0-9_-]", "-", re.split(r"[.:]", ssh.rpartition("@")[2])[0])
    guess = guess if ALIAS.fullmatch(guess) and not guess.isdigit() else "host"
    while True:
        alias = input(f"Short name for it [{guess}]: ").strip() or guess
        if not ALIAS.fullmatch(alias):
            print("Use only letters, digits, _ and -.")
        elif alias in taken:
            print(f"{alias} is already used.")
        else:
            return alias


def init() -> int:
    path = config_path()
    data = {"version": 1, "hosts": []}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as e:
            raise ConfigError(f"cannot read {path}: {e}") from None
        parse_config(data)
        print(f"Adding to {path}")
    else:
        me = _entry("local", detect_script.detect(), local=True)
        if url := _answering("http://127.0.0.1:61208"):
            me["glances"] = {"url": url}
        data["hosts"].append(me)
        print(f"This machine: {me['os']}, shells: {', '.join(me['shells'])}")
    print("Add the other machines. SSH keys must already work; docs/setup.md shows how.")
    while ssh := input("\nSSH address, like user@192.168.1.20 (empty to finish): ").strip():
        if not SSH_TARGET.fullmatch(ssh) or ssh.startswith("root@"):
            print("Use user@address or a name from your SSH config, and a normal user instead of root.")
            continue
        try:
            found = _find(ssh)
        except StartFailure as e:
            print(f"Cannot use {ssh}: {e}\n  FIX: {hint(str(e), ssh)}")
            continue
        entry = _entry(_ask_alias(ssh, {h["alias"] for h in data["hosts"]}), found, ssh=ssh, python=found["python_name"])
        if url := glances_url(ssh):
            entry["glances"] = {"url": url}
        print(json.dumps(entry, indent=2))
        if input("Add it? [y/n]: ").strip().lower() in ("y", "yes"):
            data["hosts"].append(entry)
    parse_config(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.with_name(f"{path.name}.{time.strftime('%Y%m%d-%H%M%S')}.bak").write_bytes(path.read_bytes())
    temp = path.with_name(path.name + ".new")
    temp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)
    print(f"\nSaved {path}\nNext: smart-run doctor")
    return 0


# --- doctor ---


class _Report:
    def __init__(self):
        self.failed = False

    def ok(self, text):
        print(f"  ok    {text}")

    def note(self, text):
        print(f"  note  {text}")

    def bad(self, text, fix):
        self.failed = True
        print(f"  FAIL  {text}\n        FIX: {fix}")


def _check_remote(r: _Report, cfg: Config, host: Host) -> None:
    try:
        before = time.time()
        found = detect_host(host)
        after = time.time()
    except StartFailure as e:
        return r.bad(f"SSH and Python: {e}", hint(str(e), host.ssh))
    version = ".".join(map(str, found["python"]))
    if found["python"] < [3, 9]:
        return r.bad(f"Python {version} is too old", "install Python 3.9 or newer there, or set \"python\" to its full path")
    r.ok(f"SSH, and Python {version}")
    if found["os"] != host.os:
        r.bad(f"this is a {found['os']} machine", f"set \"os\" to \"{found['os']}\" for {host.alias}")
    if found["admin"]:
        if host.os == "windows":
            r.note("SSH logs in with administrator rights, so commands there have them too")
        else:
            return r.bad("SSH logs in as root", "use a normal user in \"ssh\"")
    if found["time"] < before - 2 or found["time"] > after + 2:
        r.bad("the clocks differ by more than 2 seconds, which confuses build tools", "turn on automatic time on both machines")
    sample = bytes(range(256)) * 64
    echo = f"d=b.read({len(sample)});sys.stdout.buffer.write(d)"
    try:
        if run_script(host, "import sys\nb=sys.stdin.buffer\n" + echo, sample) != sample:
            raise StartFailure("data changed on the way")
        r.ok("data survives the round trip")
    except StartFailure as e:
        return r.bad(f"round trip: {e}", "set the SSH server's default shell on that machine back to its standard one")
    for name, path in host.shells.items():
        request = {"workspace_root": host.workspace_root, "name": "doctor", "inner": "doctor", "path": None, "subdir": "",
                   "mode": "none", "shell": name, "shell_path": path, "command": "exit 7", "program": None, "env": {},
                   "path_prepend": list(host.path_prepend), "timeout": 30, "setup": None, "setup_inputs": [], "pull": []}
        try:
            code = run_remote(host, request, sync=lambda s, h: None, pull=None, on_output=lambda n, d: None,
                              on_message=print, cancel=threading.Event()).exit_code
            if code != 7:
                raise StartFailure(f"expected exit code 7, got {code}")
            r.ok(f"{name} runs in {host.workspace_root}")
        except Exception as e:
            r.bad(f"{name} at {path}: {e}", f"correct \"shells\" or \"workspace_root\" for {host.alias}; found there: {found['shells']}")
    if os.name != "nt" and host.os != "windows":
        r.note("rsync is used for copying" if found["rsync"] and shutil.which("rsync") else "rsync is missing on one side, so our own sync is used")
    if host.sync == "rsync" and not found["rsync"]:
        r.bad("rsync is missing there", "install rsync, or set \"sync\" to \"auto\"")


def _check_common(r: _Report, host: Host) -> None:
    if host.glances:
        secret = host.glances.password_file and Path(host.glances.password_file).expanduser()
        if secret and os.name != "nt" and secret.exists() and secret.stat().st_mode & 0o077:
            r.bad(f"other users can read {secret}", f"chmod 600 {secret}")
        try:
            metrics.glances(host, gpu=False)
            r.ok(f"Glances at {host.glances.url}")
        except metrics._Unusable as e:
            r.bad(str(e), f"check Glances 5 is running at {host.glances.url} and its password; the slower probe is used until then")
    else:
        r.note("no Glances set up, so the slower probe is used")
    m = metrics.probe(replace(host, glances=None), gpu=True)
    if not m.online:
        return r.bad(f"reading load: {m.error}", "run this again; if it stays, please report it")
    r.ok(f"load readings, {m.cores} cores")
    for g in m.gpus:
        r.ok(f"GPU {g.name}: " + ("free memory unknown" if g.free_mb is None else f"{g.free_mb:.0f} MB free"))
    if not m.gpus:
        r.note("no GPU with readable memory, so --gpu skips this machine")


def doctor(cfg: Config) -> int:
    r = _Report()
    for host in cfg.hosts:
        print(f"{host.alias} ({host.ssh or 'this machine'})")
        if host.local:
            for name, path in host.shells.items():
                if shutil.which(os.path.expanduser(path)):
                    r.ok(f"{name} at {path}")
                else:
                    r.bad(f"{name} not found at {path}", f"correct \"shells\" for {host.alias}")
            _check_common(r, host)
        else:
            failed, r.failed = r.failed, False
            _check_remote(r, cfg, host)
            reachable, r.failed = not r.failed, r.failed or failed
            if reachable:
                _check_common(r, host)
    print("\nSome checks failed." if r.failed else "\nEverything works.")
    return 1 if r.failed else 0


# --- trust ---


def trust_project() -> int:
    root = files.find_root(Path.cwd())
    project = load_project(root)
    if not project.setup:
        print(f"{root} has no setup step, so there is nothing to approve.")
        return 0
    # repr, so a repository cannot hide part of the command with control characters
    print(f"Project: {root}\nSetup command: {project.setup!r}\nRuns again when these change: {', '.join(map(repr, project.setup_inputs)) or '(nothing)'}")
    if not sys.stdin.isatty():
        raise ConfigError("approving needs a person at a terminal; run it there yourself")
    if input("Allow this command to run on your other machines? [y/n]: ").strip().lower() not in ("y", "yes"):
        print("Not approved.")
        return 1
    trust(root, project)
    print("Approved.")
    return 0

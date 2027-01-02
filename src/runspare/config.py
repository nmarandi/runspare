"""Load and validate hosts.json and .runspare.json."""

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

OSES = ("windows", "macos", "linux")
SHELLS = ("bash", "sh", "zsh", "powershell")
SYNC_MODES = ("auto", "builtin", "rsync", "syncthing", "git", "none")
PROJECT_FILE = ".runspare.json"

ALIAS = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*")
SSH_TARGET = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+\\-]*(@[A-Za-z0-9_][A-Za-z0-9_.:-]*)?")
# This is the one config value placed in a remote shell line, so no spaces or shell characters.
PYTHON = re.compile(r"[A-Za-z0-9_./~][A-Za-z0-9_./\\:~-]*( -3(\.\d+)?)?")


class ConfigError(Exception):
    """A problem the user has to fix. The message is shown as is."""


@dataclass(frozen=True)
class Glances:
    url: str
    username: str = "glances"
    password_file: str | None = None


@dataclass(frozen=True)
class Host:
    alias: str
    os: str
    ssh: str | None
    local: bool
    python: str
    shells: dict
    workspace_root: str
    tags: frozenset
    path_prepend: tuple
    sync: str
    synced_roots: dict
    glances: Glances | None


@dataclass(frozen=True)
class Config:
    hosts: tuple
    margin: float
    cpu_weight: float
    mem_weight: float
    min_free_vram_mb: float
    allow: tuple
    deny: tuple
    history_runs: int  # how many runs `runspare stats` remembers; 0 saves none
    live_seconds: int  # time between two readings on the page of `runspare stats`
    busy_cpu_percent: float  # a machine above one of these two gets no new task
    busy_memory_percent: float
    max_wait_minutes: float  # then a waiting task runs anyway; 0 never waits

    @property
    def local(self) -> Host:
        return next(h for h in self.hosts if h.local)

    def host(self, alias: str) -> Host:
        for host in self.hosts:
            if host.alias == alias:
                return host
        raise ConfigError(f"unknown host {alias!r}; known hosts: {', '.join(h.alias for h in self.hosts)}")


@dataclass(frozen=True)
class Project:
    sync: str | None = None
    exclude: tuple = ()
    include: tuple = ()
    pull: tuple = ()
    needs: tuple = ()
    shell: str | None = None
    setup: str | None = None
    setup_inputs: tuple = ()


def state_dir() -> Path:
    return Path.home() / ".runspare"


class _Reader:
    """Take typed values out of a JSON object, then complain about what is left."""

    def __init__(self, data, where):
        if not isinstance(data, dict):
            raise ConfigError(f"{where}: expected an object")
        self.data, self.where = dict(data), where

    def take(self, key, kind, default=None):
        if key not in self.data:
            return default
        value = self.data.pop(key)
        number_ok = kind is float and isinstance(value, (int, float)) and not isinstance(value, bool)
        if not (number_ok or (kind is not float and type(value) is kind)):
            raise ConfigError(f"{self.where}: {key} must be a {'number' if kind is float else kind.__name__}")
        return value

    def strings(self, key):
        value = self.take(key, list, [])
        if not all(isinstance(v, str) and v for v in value):
            raise ConfigError(f"{self.where}: {key} must be a list of strings")
        return tuple(value)

    def string_map(self, key):
        value = self.take(key, dict, {})
        if not all(isinstance(v, str) and v for v in value.values()):
            raise ConfigError(f"{self.where}: {key} must map names to strings")
        return value

    def choice(self, key, options, default=None):
        value = self.take(key, str, default)
        if value is not None and value not in options:
            raise ConfigError(f"{self.where}: {key} must be one of {', '.join(options)}")
        return value

    def done(self):
        if self.data:
            raise ConfigError(f"{self.where}: unknown key {', '.join(sorted(self.data))}")


def _regexes(reader, key):
    try:
        return tuple(re.compile(p) for p in reader.strings(key))
    except re.error as e:
        raise ConfigError(f"{reader.where}: {key} has a bad pattern: {e}") from None


def _glances(data, where):
    r = _Reader(data, where)
    url = r.take("url", str, "")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.query:
        raise ConfigError(f"{where}: url must look like http://192.168.1.20:61208")
    result = Glances(url.rstrip("/"), r.take("username", str, "glances"), r.take("password_file", str))
    r.done()
    return result


def _host(data, where):
    r = _Reader(data, where)
    alias = r.take("alias", str, "")
    if not ALIAS.fullmatch(alias):
        raise ConfigError(f"{where}: alias may only use letters, digits, _ and -")
    r.where = f"host {alias}"
    local = r.take("local", bool, False)
    system = r.choice("os", OSES)
    if system is None:
        raise ConfigError(f"{r.where}: os is required ({', '.join(OSES)})")
    ssh = r.take("ssh", str)
    if local == (ssh is not None):
        raise ConfigError(f"{r.where}: needs either \"local\": true or an ssh target")
    if ssh is not None and not SSH_TARGET.fullmatch(ssh):
        raise ConfigError(f"{r.where}: ssh must be user@address or a name from your SSH config")
    if ssh is not None and ssh.startswith("root@"):
        raise ConfigError(f"{r.where}: use a normal user, not root")
    python = r.take("python", str, "python" if system == "windows" else "python3")
    if not PYTHON.fullmatch(python):
        raise ConfigError(f"{r.where}: python must be a program name or a path without spaces")
    shells = r.string_map("shells") or ({"powershell": "powershell"} if system == "windows" else {"bash": "bash", "sh": "sh"})
    if set(shells) - set(SHELLS):
        raise ConfigError(f"{r.where}: shells must be from {', '.join(SHELLS)}")
    glances = r.take("glances", dict)
    host = Host(
        alias=alias, os=system, ssh=ssh, local=local, python=python, shells=shells,
        workspace_root=r.take("workspace_root", str, "~/.runspare/workspaces"),
        tags=frozenset(r.strings("tags")) | {system},
        path_prepend=r.strings("path_prepend"),
        sync=r.choice("sync", SYNC_MODES, "auto"),
        synced_roots=r.string_map("synced_roots"),
        glances=_glances(glances, f"{r.where} glances") if glances is not None else None,
    )
    r.done()
    return host


def parse_config(data) -> Config:
    r = _Reader(data, "hosts.json")
    if r.take("version", int) != 1:
        raise ConfigError("hosts.json: version must be 1")
    hosts = tuple(_host(h, f"host number {i}") for i, h in enumerate(r.take("hosts", list, []), 1))
    if len({h.alias for h in hosts}) != len(hosts):
        raise ConfigError("hosts.json: two hosts have the same alias")
    if sum(h.local for h in hosts) != 1:
        raise ConfigError("hosts.json: exactly one host must have \"local\": true")
    w = _Reader(r.take("weights", dict, {"cpu": 0.6, "mem": 0.4}), "weights")
    cpu, mem = w.take("cpu", float, 0.0), w.take("mem", float, 0.0)
    w.done()
    if not (cpu >= 0 and mem >= 0 and abs(cpu + mem - 1) < 1e-6):
        raise ConfigError("weights: cpu and mem must not be negative and must add up to 1")
    margin = r.take("margin", float, 0.08)
    vram = r.take("min_free_vram_mb", float, 2048)
    if not (0 <= margin <= 1 and vram >= 0):
        raise ConfigError("hosts.json: margin must be from 0 to 1, and min_free_vram_mb must not be negative")
    history_runs = r.take("history_runs", int, 10_000)
    if history_runs < 0:
        raise ConfigError("hosts.json: history_runs must be 0 (save nothing) or more")
    live_seconds = r.take("live_seconds", int, 5)
    if not 1 <= live_seconds <= 60:
        raise ConfigError("hosts.json: live_seconds must be from 1 to 60")
    limits = []
    for key, default in (("busy_cpu_percent", 90), ("busy_memory_percent", 85)):
        limits.append(r.take(key, float, default))
        if not 1 <= limits[-1] <= 100:
            raise ConfigError(f"hosts.json: {key} must be from 1 to 100")
    max_wait = r.take("max_wait_minutes", float, 10)
    if not 0 <= max_wait <= 1440:
        raise ConfigError("hosts.json: max_wait_minutes must be from 0 (never wait) to 1440")
    config = Config(hosts, margin, cpu, mem, vram, _regexes(r, "allow"), _regexes(r, "deny"), history_runs, live_seconds, *limits, max_wait)
    r.done()
    return config


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"cannot read {path}: {e}") from None


def config_path() -> Path:
    return Path(os.environ.get("RUNSPARE_CONFIG") or state_dir() / "hosts.json").expanduser()


def load_config(path: Path | None = None) -> Config:
    path = path or config_path()
    if not path.exists():
        raise ConfigError(f"{path} does not exist; create it with: runspare init (or: uvx runspare init)")
    return parse_config(_read_json(path))


def load_project(root: Path) -> Project:
    """Read a project's own settings. The file may come from a stranger's repository."""
    path = root / PROJECT_FILE
    if not path.exists():
        return Project()
    r = _Reader(_read_json(path), str(path))
    project = Project(
        sync=r.choice("sync", SYNC_MODES), exclude=r.strings("exclude"), include=r.strings("include"),
        pull=r.strings("pull"), needs=r.strings("needs"), shell=r.choice("shell", SHELLS),
        setup=r.take("setup", str), setup_inputs=r.strings("setup_inputs"),
    )
    r.done()
    return project


def check_command(cfg: Config, command: str) -> None:
    """Guard against accidents. This is not a security boundary."""
    for pattern in cfg.deny:
        if pattern.search(command):
            raise ConfigError(f"command matches the deny rule {pattern.pattern!r}")
    if cfg.allow and not any(p.search(command) for p in cfg.allow):
        raise ConfigError("command matches no allow rule")

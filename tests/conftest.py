import sys

import pytest

from runspare.config import parse_config


@pytest.fixture(autouse=True)
def home(tmp_path_factory, monkeypatch):
    """Keep every test away from the real ~/.runspare."""
    path = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("USERPROFILE", str(path))
    for name in ("RUNSPARE_CONFIG", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):  # an agent may run the tests
        monkeypatch.delenv(name, raising=False)
    return path


OS = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")


@pytest.fixture
def config():
    """Build a Config from short host overrides: config(local={...}, a={...}). Commands never wait in line, unless asked."""

    def build(local=None, top=None, **remotes):
        hosts = [{"alias": "local", "local": True, "os": "linux", "shells": {"bash": "/bin/bash"}, **(local or {})}]
        for alias, extra in remotes.items():
            hosts.append({"alias": alias, "ssh": alias, "os": "linux", "shells": {"bash": "/bin/bash"}, **extra})
        return parse_config({"version": 1, "hosts": hosts, "max_wait_minutes": 0, **(top or {})})

    return build

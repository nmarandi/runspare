import sys

import pytest

from smart_run.config import parse_config


@pytest.fixture(autouse=True)
def home(tmp_path_factory, monkeypatch):
    """Keep every test away from the real ~/.smart-run."""
    path = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("USERPROFILE", str(path))
    monkeypatch.delenv("SMART_RUN_CONFIG", raising=False)
    return path


OS = {"win32": "windows", "darwin": "macos"}.get(sys.platform, "linux")


@pytest.fixture
def config():
    """Build a Config from short host overrides: config(local={...}, a={...})."""

    def build(local=None, top=None, **remotes):
        hosts = [{"alias": "local", "local": True, "os": "linux", "shells": {"bash": "/bin/bash"}, **(local or {})}]
        for alias, extra in remotes.items():
            hosts.append({"alias": alias, "ssh": alias, "os": "linux", "shells": {"bash": "/bin/bash"}, **extra})
        return parse_config({"version": 1, "hosts": hosts, **(top or {})})

    return build

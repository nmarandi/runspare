import json
import os
import subprocess
import sys
import threading
import time

import anyio
import pytest
from mcp import Client, StdioServerParameters

from runspare.mcp_server import Capture, prune

from conftest import OS
from test_runner import grandchild, still_growing, wait_for
from test_shells import SHELLS

PY = sys.executable
SHELL = next(iter(SHELLS))


@pytest.fixture
def ask(home, tmp_path):
    """ask(tool, arguments) talks to the real server over stdio."""
    (home / ".runspare").mkdir(exist_ok=True)
    config = {"version": 1, "max_wait_minutes": 0, "hosts": [{"alias": "local", "local": True, "os": OS, "shells": SHELLS}]}
    (home / ".runspare" / "hosts.json").write_text(json.dumps(config))
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}

    def go(tool=None, give_up=None, **arguments):
        with Talk(env) as talk:
            if tool is None:
                return talk.ask("tools/list")["tools"]
            if give_up:
                number = talk.send("tools/call", {"name": tool, "arguments": arguments})
                wait_for(give_up)
                talk.send("notifications/cancelled", {"requestId": number}, notify=True)
                time.sleep(3)  # the command must be gone while the server still runs
                assert not still_growing(give_up)
                return talk.ask("tools/list")["tools"]
            return json.loads(talk.ask("tools/call", {"name": tool, "arguments": arguments})["content"][0]["text"])

    go.env = env
    return go


class Talk:
    """A minimal MCP client, so these tests do not depend on the SDK's own one."""

    def __init__(self, env):
        self.process = subprocess.Popen([PY, "-m", "runspare.cli", "mcp"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.number = 0
        self.ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}})
        self.send("notifications/initialized", notify=True)

    def send(self, method, params=None, notify=False):
        message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            self.number += 1
            message["id"] = self.number
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        self.process.stdin.flush()
        return self.number

    def ask(self, method, params=None):
        number = self.send(method, params)
        timer = threading.Timer(60, self.process.kill)
        timer.start()
        try:
            for line in self.process.stdout:
                answer = json.loads(line)
                if answer.get("id") == number:
                    return answer["result"]
        finally:
            timer.cancel()
        raise AssertionError("the server ended")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.process.stdin.close()
        try:
            assert self.process.wait(15) == 0
        finally:
            self.process.kill()


def command(code, *args):
    from runspare.shells import join_words

    return join_words([PY, "-c", code, *args], SHELL)


def test_exactly_three_tools(ask):
    tools = {t["name"]: t for t in ask()}
    assert set(tools) == {"get_hosts_status", "run_on_best_host", "run_on_host"}
    wanted = {"command", "cwd", "require_gpu", "pull_paths", "sync_mode", "timeout", "dry_run", "needs", "shell", "env"}
    assert set(tools["run_on_best_host"]["inputSchema"]["properties"]) == wanted
    assert set(tools["run_on_host"]["inputSchema"]["properties"]) == wanted | {"host"}


def test_status(ask):
    (row,) = ask("get_hosts_status")["hosts"]
    assert row["host"] == "local" and row["online"] and 0 <= row["score"] <= 1 and row["source"] == "local_probe"


def test_run(ask, tmp_path):
    got = ask("run_on_best_host", command=command("import sys;print('hi');sys.stderr.write('e');sys.exit(3)"), cwd=str(tmp_path), shell=SHELL)
    assert (got["status"], got["host"], got["exit_code"], got["stdout"].strip(), got["stderr"]) == ("command_failed", "local", 3, "hi", "e")
    assert got["scores"]["local"] >= 0 and os.path.exists(got["log_file"])


def test_dry_run(ask, tmp_path):
    got = ask("run_on_best_host", command="hostname", cwd=str(tmp_path), dry_run=True)
    assert got["status"] == "dry_run" and got["plan"]["command"] == "hostname" and "log_file" not in got


@pytest.mark.parametrize("change, word", [({"cwd": "relative"}, "absolute"), ({"cwd": "/no/such/folder/x"}, "folder"), ({"timeout": 0}, "timeout"),
                                          ({"command": " "}, "command"), ({"host": "me@evil"}, "unknown host"), ({"pull_paths": ["../x"]}, "pull")])
def test_bad_arguments(ask, tmp_path, change, word):
    got = ask("run_on_host", **{"host": "local", "command": "hostname", "cwd": str(tmp_path), **change})
    assert got["status"] == "dispatcher_error" and word in got["error"]


def test_output_is_capped_and_logged(ask, tmp_path):
    got = ask("run_on_best_host", command=command("import sys\nsys.stdout.write('a'*5000+'b'*50000+'c'*15000)"), cwd=str(tmp_path), shell=SHELL)
    out = got["stdout"]
    assert out.startswith("a" * 5000) and out.endswith("c" * 15000) and "50000 characters" in out and "b" not in out
    assert os.path.getsize(got["log_file"]) == 70000


def test_cancel_kills_the_command(ask, tmp_path):
    file = tmp_path / "grow"
    words = grandchild(file)
    from runspare.shells import join_words

    assert len(ask("run_on_best_host", give_up=file, command=join_words(words, SHELL), cwd=str(tmp_path), shell=SHELL)) == 3
    assert not still_growing(file)


@pytest.mark.skipif(os.name != "nt", reason="on Ubuntu 24.04 the SDK's client 2.4.1 hangs even with a bare SDK server")
def test_official_client(ask):
    async def talk():
        async with Client(StdioServerParameters(command=PY, args=["-m", "runspare.cli", "mcp"], env=ask.env)) as client:
            return len((await client.list_tools()).tools), (await client.call_tool("get_hosts_status", {})).is_error

    assert anyio.run(talk) == (3, False)


def test_closing_the_server_kills_the_command(ask, tmp_path):
    file = tmp_path / "grow"
    with Talk(ask.env) as talk:
        talk.send("tools/call", {"name": "run_on_best_host", "arguments": {"command": command(*grandchild(file)[2:]), "cwd": str(tmp_path), "shell": SHELL}})
        wait_for(file)
    assert not still_growing(file)


def test_capture():
    c = Capture()
    c.add("é".encode()[:1])
    c.add("é".encode()[1:] + b"\xff")
    assert c.text() == "é\ufffd"
    c = Capture()
    for _ in range(300):
        c.add(b"x" * 1000)
    assert "280000 characters" in c.text() and len(c.text()) < 20200


def test_prune(tmp_path):
    for i in range(60):
        (tmp_path / f"{i:03}.log").write_text("")
    prune(tmp_path, 50)
    left = sorted(p.name for p in tmp_path.iterdir())
    assert len(left) == 50 and left[0] == "010.log"

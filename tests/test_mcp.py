import json
import os
import sys

import anyio
import pytest
from mcp import Client, StdioServerParameters

from smart_run.mcp_server import Capture, prune

from conftest import OS
from test_runner import grandchild, still_growing, wait_for
from test_shells import SHELLS

PY = sys.executable
SHELL = next(iter(SHELLS))


@pytest.fixture
def ask(home, tmp_path):
    """ask(tool, arguments) talks to the real server over stdio."""
    (home / ".smart-run").mkdir()
    config = {"version": 1, "hosts": [{"alias": "local", "local": True, "os": OS, "shells": SHELLS}]}
    (home / ".smart-run" / "hosts.json").write_text(json.dumps(config))
    env = {**os.environ, "PYTHONPATH": os.path.join(os.path.dirname(os.path.dirname(__file__)), "src")}
    server = StdioServerParameters(command=PY, args=["-m", "smart_run.cli", "mcp"], env=env)

    def go(tool=None, give_up=None, **arguments):
        async def talk():
            async with Client(server) as client:
                if tool is None:
                    return (await client.list_tools()).tools
                with anyio.move_on_after(60 if give_up is None else 120) as scope:
                    if give_up:
                        async def watch():
                            await anyio.to_thread.run_sync(wait_for, give_up)
                            scope.cancel()

                        async with anyio.create_task_group() as group:
                            group.start_soon(watch)
                            await client.call_tool(tool, arguments)
                    got = await client.call_tool(tool, arguments)
                    if got.is_error:
                        return got.content[0].text
                    return json.loads(got.content[0].text)
                if give_up:  # the server must still answer, and the command must be gone
                    with anyio.fail_after(30):
                        return (await client.list_tools()).tools

        return anyio.run(talk)

    return go


def command(code, *args):
    from smart_run.shells import join_words

    return join_words([PY, "-c", code, *args], SHELL)


def test_exactly_three_tools(ask):
    tools = {t.name: t for t in ask()}
    assert set(tools) == {"get_hosts_status", "run_on_best_host", "run_on_host"}
    wanted = {"command", "cwd", "require_gpu", "pull_paths", "sync_mode", "timeout", "dry_run", "needs", "shell", "env"}
    assert set(tools["run_on_best_host"].input_schema["properties"]) == wanted
    assert set(tools["run_on_host"].input_schema["properties"]) == wanted | {"host"}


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
    from smart_run.shells import join_words

    assert len(ask("run_on_best_host", give_up=file, command=join_words(words, SHELL), cwd=str(tmp_path), shell=SHELL)) == 3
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

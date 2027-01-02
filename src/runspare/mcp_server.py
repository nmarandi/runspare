"""The MCP server: three tools over the same dispatcher as the command line."""

import os
import signal
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import anyio
import anyio.to_thread
from mcp.server.mcpserver import Context, MCPServer

from .config import SHELLS, SYNC_MODES, ConfigError, load_config, state_dir
from .dispatch import Request, Result, hosts_status, run
from .session import Cancelled
from .waiting import WAITING

HEAD, TAIL = 5_000, 15_000
KEEP_LOGS = 50
PROGRESS_SECONDS = 10

INSTRUCTIONS = """Runs heavy commands on the freest of the user's machines.
Use run_on_best_host for builds, full test suites, benchmarks, batch scripts and ML or OCR jobs. It compares the machines itself, so do not check load first.
When all machines are busy, the command waits in line and starts by itself; "waited_seconds" in the result says how long. Do not send it again.
Run quick, interactive, git and file-editing commands locally instead. After a "connection_lost" result, do not simply run the command again: it may have finished."""

running: set[threading.Event] = set()  # one cancel event per running command
server = MCPServer("runspare", instructions=INSTRUCTIONS, log_level="WARNING")


class Capture:
    """Keeps the start and the end of a stream."""

    LIMIT = 4 * (HEAD + TAIL)  # a character takes at most 4 bytes

    def __init__(self):
        self.head, self.tail, self.size = b"", b"", 0

    def add(self, data: bytes) -> None:
        self.size += len(data)
        self.head += data[: self.LIMIT - len(self.head)]
        self.tail = (self.tail + data)[-self.LIMIT:]

    def text(self) -> str:
        if self.size <= self.LIMIT:
            whole = self.head.decode("utf-8", "replace")
            if len(whole) <= HEAD + TAIL:
                return whole
            first, last, cut = whole[:HEAD], whole[-TAIL:], f"{len(whole) - HEAD - TAIL}"
        else:
            first, last = self.head.decode("utf-8", "replace")[:HEAD], self.tail.decode("utf-8", "replace")[-TAIL:]
            cut = f"about {self.size - HEAD - TAIL}"
        return f"{first}\n[... {cut} characters left out; see log_file ...]\n{last}"


def prune(folder: Path, keep: int) -> None:
    for old in sorted(folder.glob("*.log"))[:-keep]:
        try:
            old.unlink()
        except OSError:
            pass  # still open on Windows


def _open_log():
    folder = state_dir() / "logs"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 10**9:09}.log"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    prune(folder, KEEP_LOGS)
    return path, os.fdopen(descriptor, "wb")


def _work(cancel: threading.Event, say, host, command, cwd, require_gpu, pull_paths, sync_mode, timeout, dry_run, needs, shell, env):
    streams = {"stdout": Capture(), "stderr": Capture()}
    log = path = None
    lock = threading.Lock()

    def output(name, data):
        nonlocal log, path
        with lock:
            if log is None:
                path, log = _open_log()
            log.write(data)
            log.flush()
            streams[name].add(data)

    running.add(cancel)
    try:
        if not os.path.isabs(cwd) or not os.path.isdir(cwd):
            raise ConfigError(f"cwd must be an absolute path to an existing folder: {cwd!r}")
        for name, value, known in (("sync_mode", sync_mode, SYNC_MODES), ("shell", shell, (None, *SHELLS))):
            if value not in known:
                raise ConfigError(f"{name} must be one of {', '.join(k for k in known if k)}")
        request = Request(cwd=Path(cwd), command=command, host=host, gpu=require_gpu, needs=tuple(needs), pull=tuple(pull_paths),
                          sync=sync_mode, shell=shell, timeout=timeout, env=env, dry_run=dry_run)
        result = run(load_config(), request, output, say, cancel)
    except ConfigError as e:
        result = Result(error=str(e))
    except Cancelled:
        result = Result(status="cancelled", exit_code=130)
    except Exception as e:  # report it instead of ending the server
        result = Result(error=f"{type(e).__name__}: {e}")
    finally:
        running.discard(cancel)
        if log:
            log.close()
    result.log_file = path and str(path)
    answer = {k: v for k, v in asdict(result).items() if v is not None}
    if result.status in ("dry_run", "dispatcher_error"):
        return answer
    return {**answer, **{n: c.text() for n, c in streams.items()}}


async def _run(ctx: Context, *args) -> dict[str, Any]:
    cancel = threading.Event()
    doing = "running"

    def say(text):
        nonlocal doing
        doing = text if text.startswith(WAITING) else "running"

    async def tick():
        try:
            seconds = 0
            while True:
                await anyio.sleep(PROGRESS_SECONDS)
                seconds += PROGRESS_SECONDS
                await ctx.report_progress(seconds, message=f"{doing} ({seconds} seconds so far)")
        finally:  # also reached when the client cancels, while the thread below is still waited for
            cancel.set()

    async with anyio.create_task_group() as group:
        group.start_soon(tick)
        answer = await anyio.to_thread.run_sync(_work, cancel, say, *args)
        group.cancel_scope.cancel()
    return answer


@server.tool()
async def get_hosts_status() -> dict[str, Any]:
    """Show load, score (lower is freer), GPUs and tags of every configured machine. Not needed before running a command."""
    try:
        return {"hosts": await anyio.to_thread.run_sync(lambda: hosts_status(load_config()))}
    except ConfigError as e:
        return {"error": str(e)}


@server.tool()
async def run_on_best_host(ctx: Context, command: str, cwd: str, require_gpu: bool = False, pull_paths: list[str] = [],
                           sync_mode: str = "auto", timeout: float = 600, dry_run: bool = False, needs: list[str] = [],
                           shell: str | None = None, env: dict[str, str] = {}) -> dict[str, Any]:
    """Run a heavy shell command on whichever machine is freest, and wait for it.

    The project around cwd is copied there first when another machine is chosen. Files the command creates stay on that
    machine unless listed in pull_paths, which are relative to cwd.

    Args:
        command: A command line for the shell, bash unless shell says otherwise.
        cwd: Absolute path of the local folder to run in.
        require_gpu: Only machines with enough free GPU memory.
        pull_paths: Result files or folders to copy back, such as ["dist"].
        sync_mode: auto, builtin, rsync, syncthing, git or none.
        timeout: Seconds before the command is stopped, not counting the time it waits for a free machine.
        dry_run: Show the choice and the plan without running anything.
        needs: Only machines with all these tags, such as ["docker"] or ["linux"].
        shell: bash, sh, zsh or powershell.
        env: Extra environment variables. Local ones are not copied.
    """
    return await _run(ctx, None, command, cwd, require_gpu, pull_paths, sync_mode, timeout, dry_run, needs, shell, env)


@server.tool()
async def run_on_host(ctx: Context, host: str, command: str, cwd: str, require_gpu: bool = False, pull_paths: list[str] = [],
                      sync_mode: str = "auto", timeout: float = 600, dry_run: bool = False, needs: list[str] = [],
                      shell: str | None = None, env: dict[str, str] = {}) -> dict[str, Any]:
    """Run a command on one machine, by its name from get_hosts_status. Otherwise the same as run_on_best_host."""
    return await _run(ctx, host, command, cwd, require_gpu, pull_paths, sync_mode, timeout, dry_run, needs, shell, env)


def _stop():
    """Kill running commands, then exit. The SDK itself would wait until the client closes stdin."""
    end = time.monotonic() + 15
    while running and time.monotonic() < end:
        for cancel in list(running):
            cancel.set()
        time.sleep(0.05)
    os._exit(130)


def serve() -> int:
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: threading.Thread(target=_stop, daemon=True).start())
    server.run("stdio")
    return 0

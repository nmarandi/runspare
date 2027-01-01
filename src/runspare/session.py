"""SSH command lines, and the connection to runner.py on another machine."""

import json
import queue
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import runner
from .runner import RunnerError, read_frame, write_frame

HEARTBEAT_SECONDS = 10
HELLO_SECONDS = 30

# Reads a program from stdin and runs it. Constant, and safe inside double quotes in sh, cmd and PowerShell.
BOOTSTRAP = "import sys;b=sys.stdin.buffer;exec(b.read(int(b.readline())))"


SSH_OPTIONS = [
    "-o", "BatchMode=yes", "-o", "ConnectTimeout=2",
    "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
    "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes",
]


def ssh_argv(host) -> list[str]:
    return [shutil.which("ssh") or "ssh", "-T", *SSH_OPTIONS, "--", host.ssh, f'{host.python} -c "{BOOTSTRAP}"']


def program(source: str) -> bytes:
    data = source.encode()
    return b"%d\n%b" % (len(data), data)


class StartFailure(Exception):
    """The command did not start, so trying elsewhere is safe."""


class ConnectionLost(Exception):
    """The command may have run. It must not be started again."""


class Cancelled(Exception):
    pass


@dataclass
class Outcome:
    exit_code: int
    timed_out: bool
    pull_error: str | None = None


class Session:
    """A running runner.py and the frames to and from it."""

    def __init__(self, argv, on_message, cancel):
        self.on_message, self.cancel = on_message, cancel
        self.frames = queue.Queue(64)
        self.errors = b""
        self.detail = ""
        self.write_lock = threading.Lock()
        self.closed = threading.Event()
        self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        bufsize=2**18)
        self.threads = [threading.Thread(target=t, daemon=True) for t in (self._read, self._read_errors, self._heartbeat)]
        for thread in self.threads:
            thread.start()

    def _read(self):
        try:
            while not self.closed.is_set() and (got := read_frame(self.process.stdout)):
                self._put(got)
        except RunnerError as e:
            self.detail = str(e)
        except (OSError, ValueError):
            pass
        self._put(("lost", b""))

    def _put(self, frame):
        while not self.closed.is_set():
            try:
                return self.frames.put(frame, timeout=0.5)
            except queue.Full:
                pass

    def _read_errors(self):
        try:
            while data := self.process.stderr.read1(4096):
                self.errors = (self.errors + data)[-8192:]
        except (OSError, ValueError):
            pass

    def _heartbeat(self):
        while not self.closed.wait(HEARTBEAT_SECONDS):
            try:
                self.send("h")
            except RunnerError:
                return

    def send(self, kind, payload=b""):
        if self.cancel.is_set():
            raise Cancelled
        try:
            with self.write_lock:
                write_frame(self.process.stdin, kind, payload)
        except (OSError, ValueError):
            raise RunnerError(self.why_lost()) from None

    def why_lost(self):
        for thread in self.threads[:2]:
            thread.join(1)
        lines = self.errors.decode("utf-8", "replace").strip().splitlines()
        return self.detail or (lines[-1] if lines else "the connection closed")

    def receive(self, *kinds, seconds=None):
        end = None if seconds is None else time.monotonic() + seconds
        while True:
            if self.cancel.is_set():
                raise Cancelled
            if end is not None and time.monotonic() > end:
                raise RunnerError(f"no answer in {seconds} seconds")
            try:
                kind, data = self.frames.get(timeout=0.2)
            except queue.Empty:
                continue
            if kind == "L":
                self.on_message(data.decode("utf-8", "replace").rstrip())
            elif kind == "lost":
                self.frames.put(("lost", b""))
                raise RunnerError(self.why_lost())
            elif kind == "F":
                failure = json.loads(data)
                error = RunnerError(failure["error"])
                error.not_started = not failure["started"]
                raise error
            elif kind not in kinds:
                raise RunnerError(f"unexpected answer {kind!r}")
            else:
                return kind, data

    def close(self):
        """Closing stdin tells the runner to kill whatever still runs."""
        self.closed.set()
        try:
            self.process.stdin.close()
        except OSError:
            pass
        end = time.monotonic() + 8
        while self.process.poll() is None and time.monotonic() < end:
            try:  # keep the pipe moving, or the other side cannot finish
                self.frames.get(timeout=0.05)
            except queue.Empty:
                pass
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait()


def run_remote(host, request, *, sync, pull, on_output, on_message, cancel, on_command=lambda running: None) -> Outcome:
    """Run one command. sync(session, hello) sends files; pull(session, listing) fetches them.

    on_command(True) is called when the command starts and on_command(False) when it ends."""
    started = False
    outcome = None
    argv = ssh_argv(host)
    try:
        session = Session(argv, on_message, cancel)
    except OSError as e:
        raise StartFailure(f"cannot start {argv[0]}: {e}") from None
    try:
        source = program(Path(runner.__file__).read_text(encoding="utf-8"))
        try:
            session.process.stdin.write(source)
        except OSError:
            raise RunnerError(session.why_lost()) from None
        session.send("R", request)
        kind, data = session.receive("H", "B", seconds=HELLO_SECONDS)
        if kind == "B":
            raise StartFailure("busy with another command for this project")
        hello = json.loads(data)
        if not isinstance(hello["dir"], str) or not isinstance(hello["rsync"], bool):
            raise ValueError("bad greeting")
        sync(session, hello)
        session.receive("A")
        session.send("G")  # an error here means it never left this machine
        started = True
        on_command(True)
        while outcome is None:
            kind, data = session.receive("O", "E", "X")
            if kind == "X":
                end = json.loads(data)
                outcome = Outcome(end["code"], end["timed_out"])
                on_command(False)
            else:
                on_output("stdout" if kind == "O" else "stderr", data)
        if request["pull"] and not outcome.timed_out:
            pull(session, json.loads(session.receive("P")[1]))
        return outcome
    except (RunnerError, OSError, ValueError, KeyError, TypeError, IndexError, AttributeError) as e:
        if not isinstance(e, (RunnerError, OSError)):  # the other side sent something malformed
            e = RunnerError(f"unexpected data from the other machine ({type(e).__name__}: {e})")
        if outcome:
            outcome.pull_error = str(e)
            return outcome
        if started and not getattr(e, "not_started", False):
            raise ConnectionLost(str(e)) from None
        raise StartFailure(str(e)) from None
    finally:
        session.close()

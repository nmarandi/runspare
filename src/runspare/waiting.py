"""The line of tasks on this computer that wait for a free machine. Every task checks for itself; nothing else runs."""

import itertools
import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import sessions
from .config import state_dir
from .runner import Busy, FileLock, lock_soon

CHECK_SECONDS = 5  # between two measurements while waiting
SETTLE_SECONDS = 10  # until a started task shows up in the load
START_SECONDS = 120  # copying files must not keep a machine reserved for longer
MAX_COMMAND = 300
WAITING = "waiting for a free machine"
NUMBERS = itertools.count()


@contextmanager
def _alone():
    """Only one task at a time may read or change the line."""
    folder = state_dir() / "queue"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = lock_soon(folder / "line")
    try:
        yield folder
    finally:
        lock.release()


def _free(path: Path) -> bool:
    try:
        FileLock(path).release()
        return True
    except Busy:
        return False


def _tasks(folder: Path) -> list[tuple[str, dict]]:
    """Everyone in line, first one first. The lock of a task that ended without leaving is free, so it is removed."""
    found = []
    for path in sorted(folder.glob("*.task")):
        info = path.with_suffix(".json")
        if _free(path):
            path.unlink()
            info.unlink(missing_ok=True)
        else:
            found.append((path.stem, json.loads(info.read_text(encoding="utf-8"))))
    return found


class Line:
    """One task's place in line, and then its reservation of a machine until the task shows up in the load."""

    def __init__(self, about: dict):
        self.about = {**about, "command": about["command"][:MAX_COMMAND], "since": time.time()}
        self.name = f"{time.time_ns():020}-{os.getpid()}-{next(NUMBERS):09}"  # a clock tick can be 15 ms long
        self.place = self.reserved = None
        self.timers = []

    def _ahead(self, folder: Path, hosts) -> tuple[int, set]:
        """(our number in line, the machines that tasks ahead of us wait for)"""
        ahead = [task for name, task in _tasks(folder) if name < self.name]
        return len(ahead) + 1, {h for task in ahead for h in task["hosts"]} & set(hosts)

    def look(self, hosts) -> tuple[int, bool]:
        """(our number in line, whether tasks ahead wait for every machine we could use)"""
        with _alone() as folder:
            number, wanted = self._ahead(folder, hosts)
            return number, len(wanted) == len(hosts)

    def take(self, hosts, blocked: dict, pick, late: bool):
        """Reserve the machine that pick(reasons against machines) chooses. Returns (decision or None, number in line)."""
        with _alone() as folder:
            number, wanted = self._ahead(folder, hosts)
            starting = {h: "another task is just starting there" for h in hosts if not _free(folder / f"{h}.start")}
            if late:
                reasons = starting if len(starting) < len(hosts) else {}
            else:
                reasons = {**dict.fromkeys(wanted, "a task ahead in line waits for it"), **starting, **blocked}
            decision = pick(reasons)
            if decision.alias is None:
                self._join(folder, hosts)
                return None, number
            if decision.alias not in starting:
                self.reserved = FileLock(folder / f"{decision.alias}.start")
                self._release_after(START_SECONDS)
            self._remove(folder)
            return decision, number

    def _join(self, folder: Path, hosts) -> None:
        path = folder / f"{self.name}.json"
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump({**self.about, "hosts": hosts}, f)
        if not self.place:
            self.place = FileLock(path.with_suffix(".task"))

    def _remove(self, folder: Path) -> None:
        if self.place:
            self.place.release()
            self.place = None
            for end in (".task", ".json"):
                (folder / (self.name + end)).unlink(missing_ok=True)

    def _release_after(self, seconds: float) -> None:
        timer = threading.Timer(seconds, self.reserved.release)
        timer.daemon = True
        timer.start()
        self.timers.append(timer)

    def started(self) -> None:
        if self.reserved:
            self._release_after(SETTLE_SECONDS)

    def leave(self) -> None:
        for timer in self.timers:
            timer.cancel()
        self.timers.clear()
        if self.reserved:
            self.reserved.release()
            self.reserved = None
        if self.place:
            try:
                with _alone() as folder:
                    self._remove(folder)
            except (OSError, Busy):
                if self.place:  # the next task in line removes the files
                    self.place.release()
                    self.place = None


def show(now: float) -> list[dict]:
    """The line for the page."""
    if not (state_dir() / "queue").exists():
        return []
    try:
        with _alone() as folder:
            tasks = [task for _, task in _tasks(folder)]
    except (OSError, ValueError, Busy):
        return []
    return [{"project": t["project"], "command": t["command"], "seconds": max(round(now - t["since"]), 0),
             "session": sessions.title(t["agent"], t["session"]) if t.get("session") else ""} for t in tasks]

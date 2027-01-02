"""One run from start to end: measure, choose, sync, run, pull."""

import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePath

from . import files, sessions, stats, waiting
from .config import Config, ConfigError, Host, Project, check_command, load_project, state_dir
from .metrics import collect_all
from .runner import (Busy, FileLock, RunnerError, build_env, check_rel, receive_files, run_process,
                     safe_join, shell_argv)
from .scoring import choose, cpu_busy, decision_line, score_host, too_busy, why_not
from .session import SSH_OPTIONS, Cancelled, ConnectionLost, StartFailure, run_remote, ssh_argv
from .shells import first_program, join_words

KEEP_BACKUPS = 20


@dataclass(frozen=True)
class Request:
    cwd: Path
    command: str | None = None  # a shell string, or
    words: list[str] | None = None  # separate words that get quoted
    host: str | None = None
    gpu: bool = False
    needs: tuple = ()
    pull: tuple = ()
    sync: str = "auto"
    shell: str | None = None
    timeout: float | None = None
    env: dict = field(default_factory=dict)
    dry_run: bool = False


@dataclass
class Result:
    status: str = "dispatcher_error"
    host: str | None = None
    scores: dict = field(default_factory=dict)
    reasons: dict = field(default_factory=dict)
    exit_code: int = 125
    error: str | None = None
    duration_seconds: float = 0.0  # without the waiting
    waited_seconds: float = 0.0  # for a free machine
    pulled_files: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    log_file: str | None = None
    plan: dict | None = None


# --- approving a project's setup command ---


def _trust_file() -> Path:
    return state_dir() / "trusted.json"


def _trusted() -> dict:
    try:
        return json.loads(_trust_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _setup_hash(project: Project) -> str:
    return hashlib.sha256((project.setup or "").encode()).hexdigest()


def trust(root: Path, project: Project) -> None:
    _write_json(_trust_file(), {**_trusted(), str(root): _setup_hash(project)})


def is_trusted(root: Path, project: Project) -> bool:
    return _trusted().get(str(root)) == _setup_hash(project)


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}")
    temp.write_text(json.dumps(value), encoding="utf-8")
    os.replace(temp, path)


# --- pulling results back ---


def rsync_list(names: list[str]) -> bytes:
    """rsync skips listed names that start with # or ; as comments, so none may start that way."""
    return b"\0".join(b"./" + os.fsencode(n) for n in names)


def _stat(path: Path):
    try:
        info = os.stat(path)
        return info.st_size, info.st_mtime_ns
    except OSError:
        return None


class Puller:
    """Fetches result files without losing local work. Create it before the command starts."""

    def __init__(self, root: Path, paths: list[str], workspace: str):
        self.root, self.paths = root, paths
        self.state_file = state_dir() / "pulled" / f"{workspace}.json"
        self.pulled, self.warnings = [], []
        self.before = {}
        for rel in paths:
            top = root / rel
            self.before[rel] = _stat(top)
            for folder, _, names in os.walk(top):
                for name in names:
                    path = Path(folder, name)
                    self.before[path.relative_to(root).as_posix()] = _stat(path)

    def _asked_for(self, path) -> bool:
        try:
            check_rel(path, os.name == "nt")
        except RunnerError:
            return False
        return ".git" not in path.lower().split("/") and any(path == p or path.startswith(p + "/") for p in self.paths)

    def _edited(self, rel: str, path: Path) -> bool:
        if _stat(path) == self.before.get(rel):
            return False
        self.warnings.append(f"kept your version of {rel}: it changed during the run")
        return True

    def __call__(self, session, listing) -> None:
        self.warnings += [f"nothing to pull at {p}" for p in listing["missing"]]
        if listing["links"]:
            self.warnings.append(f"{listing['links']} links were not pulled")
        wanted = []
        for i, (rel, size, mtime, _) in enumerate(listing["files"]):
            if not self._asked_for(rel):
                continue
            path = safe_join(self.root, rel)
            now = _stat(path)
            same = now and now[0] == size and abs(now[1] - mtime) < 1000  # NTFS keeps steps of 100 ns
            if not same and not self._edited(rel, path):
                wanted.append(i)
        session.send("W", wanted)
        asked = set(wanted)

        try:
            last = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            last = {}
        backup = state_dir() / "backups" / f"{time.strftime('%Y-%m-%d_%H-%M-%S')}_{os.getpid()}_{threading.get_ident()}"
        temp = self.root / f".runspare-{os.getpid()}-{threading.get_ident()}.tmp"

        def place(i, temp):
            if i not in asked:
                raise RunnerError("the other machine sent a file it was not asked for")
            rel, _, mtime, executable = listing["files"][i]
            path = safe_join(self.root, rel)
            if self._edited(rel, path):
                temp.unlink()
                return
            now = _stat(path)
            if now and list(now) != last.get(rel):
                copy = backup / rel
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, copy)
            path.parent.mkdir(parents=True, exist_ok=True)
            if executable:
                os.chmod(temp, 0o755)
            os.utime(temp, ns=(mtime, mtime))
            os.replace(temp, path)
            last[rel] = list(_stat(path))
            self.pulled.append(rel)

        try:
            receive_files(session.receive, temp, place)
        finally:
            temp.unlink(missing_ok=True)
            if self.pulled:
                _write_json(self.state_file, last)
            if backup.exists():
                self.warnings.append(f"replaced files were saved in {backup}")
                for old in sorted(backup.parent.iterdir())[:-KEEP_BACKUPS]:
                    shutil.rmtree(old, ignore_errors=True)


def _pull_paths(root: Path, cwd: Path, asked, project: Project) -> list[str]:
    found = []
    for base, paths in ((cwd, asked), (root, project.pull)):
        for raw in paths:
            rel = raw.replace("\\", "/").rstrip("/") if os.name == "nt" else raw.rstrip("/")
            rel = rel[2:] if rel.startswith("./") else rel
            try:
                check_rel(rel, os.name == "nt")
            except RunnerError:
                raise ConfigError(f"cannot pull {raw!r}: use a path inside the project, and not the whole project") from None
            if ".git" in rel.lower().split("/"):
                raise ConfigError(f"cannot pull {raw!r}: .git is never pulled")
            found.append((base / rel).relative_to(root).as_posix())
    return list(dict.fromkeys(found))


# --- one run ---


def save_run(cfg: Config, row: dict) -> str | None:
    """Remember a run for `runspare stats`. Returns what went wrong, because that must never fail the run itself."""
    if cfg.history_runs:
        try:
            stats.save(row, cfg.history_runs)
        except (OSError, Busy) as e:
            return f"this run is missing from the history: {e}"
    return None


class _Run:
    def __init__(self, cfg: Config, req: Request, on_output, on_message, cancel):
        self.cfg, self.req = cfg, req
        self.on_output, self.on_message, self.cancel = on_output, on_message, cancel
        self.cwd = Path(os.path.realpath(req.cwd))
        self.root = files.find_root(self.cwd)
        self.project = load_project(self.root)
        self.shell = req.shell or self.project.shell or "bash"
        self.command = req.command if req.command is not None else join_words(req.words or [], self.shell)
        if not self.command.strip() or "\0" in self.command:
            raise ConfigError("no command to run")
        check_command(cfg, self.command)
        for name, value in req.env.items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or "\0" in value:
                raise ConfigError(f"bad environment variable name or value: {name!r}")
        if req.timeout is not None and not req.timeout > 0:
            raise ConfigError("timeout must be more than 0")
        self.needs = (*req.needs, *self.project.needs)
        self.pull = _pull_paths(self.root, self.cwd, req.pull, self.project)
        self.result = Result()
        self.started = self.ended = None  # when the command itself ran
        self.line = None  # our place among the tasks that wait for a free machine

    def warn(self, text: str) -> None:
        self.result.warnings.append(text)
        self.on_message(f"warning: {text}")

    def fail(self, error: str) -> Result:
        self.result.error = error
        return self.result

    def mode(self, host: Host) -> str:
        return next((m for m in (self.req.sync, self.project.sync, host.sync) if m and m != "auto"), "auto")

    def untrusted(self, host: Host) -> str | None:
        if self.project.setup and self.mode(host) not in ("syncthing", "none") and not is_trusted(self.root, self.project):
            return "this project's setup step is not approved yet; run: runspare trust"
        return None

    def on_command(self, running: bool) -> None:
        if running:
            self.started, self.ended = time.monotonic(), None
            if self.line:
                self.line.started()
        else:
            self.ended = time.monotonic()

    def save(self, began: float) -> None:
        if self.started is None or self.result.status in ("dispatcher_error", "dry_run"):
            return
        subdir = self.cwd.relative_to(self.root).as_posix()
        problem = save_run(self.cfg, {
            "time": round(began + self.result.waited_seconds), "folder": str(self.cwd), "project": self.root.name + ("" if subdir == "." else f"/{subdir}"),
            "command": self.command, "host": self.result.host, "status": self.result.status,
            "total": self.result.duration_seconds, "run": round((self.ended or time.monotonic()) - self.started, 2), **sessions.current()})
        if problem:
            self.warn(problem)

    def go(self) -> Result:
        start, began = time.monotonic(), time.time()
        lock = None
        try:
            if not self.req.dry_run:
                key = hashlib.sha256(f"{self.cwd}\n{self.command}".encode("utf-8", "surrogateescape")).hexdigest()
                folder = state_dir() / "locks"
                folder.mkdir(parents=True, exist_ok=True)
                try:
                    lock = FileLock(folder / key)
                except Busy:
                    return self.fail("this command is already running in this folder")
            return self.on_chosen_host() if self.req.host else self.on_best_host()
        except (Cancelled, KeyboardInterrupt):
            self.result.status = "cancelled"
            raise
        finally:
            if self.line:
                self.line.leave()
            self.result.duration_seconds = round(time.monotonic() - start - self.result.waited_seconds, 2)
            self.save(began)
            if lock:
                lock.release()

    def on_chosen_host(self) -> Result:
        host = self.cfg.host(self.req.host)
        self.result.host = host.alias
        if self.shell not in host.shells:
            return self.fail(f"host {host.alias} has no {self.shell} shell configured")
        if not host.local and (reason := self.untrusted(host)):
            return self.fail(reason)
        if self.req.gpu or self.needs:
            m = collect_all([host], self.req.gpu)[host.alias]
            if reason := why_not(self.cfg, host, m, gpu=self.req.gpu, needs=self.needs, shell=self.shell):
                self.warn(f"{host.alias}: {reason}")
        self.on_message(f"chosen by you -> {'LOCAL' if host.local else f'REMOTE ({host.alias})'}")
        try:
            return self.on_host(host)
        except (StartFailure, ConfigError) as e:
            return self.fail(str(e))

    def on_best_host(self) -> Result:
        excluded = {h.alias: reason for h in self.cfg.hosts if not h.local and (reason := self.untrusted(h))}
        for reason in set(excluded.values()):
            self.warn(reason)
        if self.cfg.max_wait_minutes and not self.req.dry_run:
            self.line = waiting.Line({"project": self.root.name, "command": self.command, **sessions.current()})
        deadline = time.monotonic() + self.cfg.max_wait_minutes * 60
        while True:
            decision = self.decide(excluded, deadline)
            self.result.scores, self.result.reasons, self.result.host = decision.scores, decision.reasons, decision.alias
            for text in decision.warnings:
                self.warn(text)
            self.on_message(decision_line(self.cfg, decision))
            if decision.alias is None:
                return self.fail("no host can take this command: " + "; ".join(f"{a}: {r}" for a, r in decision.reasons.items()))
            host = self.cfg.host(decision.alias)
            try:
                return self.on_host(host)
            except (StartFailure, ConfigError) as e:
                excluded[host.alias] = str(e)
                self.warn(f"{host.alias} could not start the command: {e}")
                if self.line:
                    self.line.leave()

    def decide(self, excluded: dict, deadline: float):
        """Choose a host, and wait in line while all that could take the command are busy."""
        def pick(more):
            return choose(self.cfg, metrics, gpu=self.req.gpu, needs=self.needs, shell=self.shell, excluded={**more, **excluded})

        began, told, before = time.monotonic(), None, {}
        try:
            while True:
                metrics = collect_all(self.cfg.hosts, self.req.gpu)
                if self.cancel.is_set():
                    raise Cancelled
                decision = pick({})
                usable = [h for h in self.cfg.hosts if h.alias not in decision.reasons]
                busy = {h.alias: why for h in usable if (why := too_busy(self.cfg, h, metrics[h.alias]))}
                if self.req.dry_run and self.cfg.max_wait_minutes and usable and len(busy) == len(usable):
                    self.on_message("every machine is busy, so a real run would wait for a free one")
                if not self.line or decision.alias is None:
                    return decision
                names = [h.alias for h in usable]
                try:
                    found, place = self.line.take(names, {**before, **busy}, pick, late=time.monotonic() >= deadline)
                    while not found:
                        if place != told:
                            told = place
                            why = "; ".join(f"{a}: {reason}" for a, reason in busy.items()) or "other tasks go first"
                            self.on_message(f"{waiting.WAITING}, number {place} in line ({why}). This task starts by itself, "
                                            f"in {math.ceil(max(deadline - time.monotonic(), 1) / 60)} min at the latest")
                        place, blocked = self.line.look(names)
                        left = deadline - time.monotonic()
                        if self.cancel.wait(max(min(1 if blocked else waiting.CHECK_SECONDS, left), 0)):
                            raise Cancelled
                        if not blocked or left <= 0:
                            break
                except (OSError, Busy) as e:
                    self.warn(f"the waiting line does not work, so this starts now: {e}")
                    return decision
                if found:
                    if told and time.monotonic() >= deadline:
                        self.warn(f"no machine got free in {self.cfg.max_wait_minutes:g} minutes, so this starts anyway on the freest one")
                    return found
                before = {a: "busy a moment ago" for a in busy}
        finally:
            if told:
                self.result.waited_seconds = round(self.result.waited_seconds + time.monotonic() - began, 2)

    def on_host(self, host: Host) -> Result:
        self.started = self.ended = None
        code, timed_out = self.locally(host) if host.local else self.remotely(host)
        if self.result.status in ("dry_run", "connection_lost"):
            return self.result
        self.result.status = "timeout" if timed_out else "command_failed" if code else "ok"
        self.result.exit_code = 124 if timed_out else code
        return self.result

    def dry(self, **plan):
        self.result.status, self.result.exit_code, self.result.plan = "dry_run", 0, plan
        return 0, False

    def locally(self, host: Host):
        argv, extra = shell_argv(self.shell, os.path.expanduser(host.shells[self.shell]), self.command)
        if self.req.dry_run:
            return self.dry(host=host.alias, command=self.command, cwd=str(self.cwd), env=sorted(self.req.env))
        try:
            outcome = run_process(argv, self.cwd, {**build_env(host.path_prepend, self.req.env), **extra}, self.req.timeout,
                                  self.on_output, self.cancel.is_set, lambda tree: self.on_command(True))
            self.on_command(False)
        except OSError as e:
            raise StartFailure(f"cannot start {argv[0]}: {e}") from None
        if self.cancel.is_set():
            raise Cancelled
        return outcome

    def synced_path(self, host: Host) -> str | None:
        """Where this project already is on the host, according to synced_roots."""
        best = None
        for here, there in host.synced_roots.items():
            here = Path(os.path.realpath(os.path.expanduser(here)))
            if self.root.is_relative_to(here) and (best is None or len(here.parts) > best[0]):
                best = len(here.parts), "/".join([there.rstrip("/\\"), *self.root.relative_to(here).parts])
        return best and best[1]

    def remotely(self, host: Host):
        mode = self.mode(host)
        name, inner = files.workspace_name(self.root, create=not self.req.dry_run)
        path = self.synced_path(host) if mode in ("syncthing", "none") else None
        if mode == "syncthing":
            if not path:
                raise StartFailure(f"synced_roots for {host.alias} does not cover {self.root}")
            self.warn("Syncthing mode: your last edits may not have arrived yet")
        sync, entries = (lambda session, hello: None), []
        if mode == "none":
            name += "-none"  # a folder of its own, without files from earlier syncs
        if mode == "git":
            name += "-git"
            commit = files.clean_commit(self.root)
            sync = lambda session, hello: files.send_commit(session, self.root, commit)
        elif mode in ("auto", "builtin", "rsync"):
            entries, warnings = files.list_files(self.root, self.project, host.os)
            for text in warnings:
                self.warn(text)
            sync = lambda session, hello: self.send(session, hello, host, mode, entries)
        subdir = self.cwd.relative_to(self.root).as_posix()
        request = {
            "workspace_root": host.workspace_root, "name": name, "inner": inner, "path": path,
            "subdir": "" if subdir == "." else subdir,
            "mode": mode if mode in ("git", "none") else "none" if mode == "syncthing" else "files",
            "shell": self.shell, "shell_path": host.shells[self.shell], "command": self.command,
            "program": first_program(self.command), "env": self.req.env, "path_prepend": list(host.path_prepend),
            "timeout": self.req.timeout, "pull": self.pull,
            "setup": None if mode in ("syncthing", "none") else self.project.setup,
            "setup_inputs": list(self.project.setup_inputs),
        }
        if self.req.dry_run:
            return self.dry(host=host.alias, sync=mode, files=len(entries), bytes=sum(e.size for e in entries),
                            ssh=ssh_argv(host), request={**request, "env": dict.fromkeys(self.req.env, "(hidden)")})
        puller = Puller(self.root, self.pull, name)
        self.result.pulled_files = puller.pulled
        try:
            outcome = run_remote(host, request, sync=sync, pull=puller, on_output=self.on_output,
                                 on_message=self.on_message, cancel=self.cancel, on_command=self.on_command)
        except ConnectionLost as e:
            self.result.status = "connection_lost"
            self.fail(f"lost {host.alias} while the command was running, so it may or may not have finished: {e}")
            return 125, False
        finally:
            for text in puller.warnings:
                self.warn(text)
        if outcome.pull_error:
            self.warn(f"pulling files back failed: {outcome.pull_error}")
        return outcome.exit_code, outcome.timed_out

    def send(self, session, hello, host: Host, mode: str, entries) -> None:
        possible = os.name != "nt" and host.os != "windows" and hello["rsync"] and shutil.which("rsync")
        if mode == "rsync" and not possible:
            raise RunnerError("rsync mode needs rsync on both machines, and neither may be native Windows")
        use_rsync = mode == "rsync" or (mode == "auto" and possible and re.fullmatch(r"[A-Za-z0-9_./-]+", hello["dir"]))
        sent = files.send_files(session, self.root, entries,
                                (lambda names: self.rsync(host, hello["dir"], names)) if use_rsync else None)
        self.on_message(f"sent {len(sent)} of {len(entries)} files")

    def rsync(self, host: Host, folder: str, names: list[str]) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_./-]+", folder):
            raise RunnerError(f"rsync mode needs a workspace folder without special characters: {folder}")
        user, at, address = host.ssh.rpartition("@")
        target = f"{user}{at}[{address}]" if ":" in address else host.ssh
        errors = []
        with tempfile.TemporaryDirectory() as temp:
            listing = PurePath(temp, "files")
            Path(listing).write_bytes(rsync_list(names))
            argv = ["rsync", "-ltpz", "--from0", f"--files-from={listing}", "-e", " ".join(["ssh", *SSH_OPTIONS]),
                    f"{self.root}/", f"{target}:{folder}/"]
            code, _ = run_process(argv, None, None, None, lambda n, d: errors.append(d), self.cancel.is_set)
        if self.cancel.is_set():
            raise Cancelled
        if code not in (0, 24):  # 24: some files vanished meanwhile; the next sync repairs that
            raise RunnerError("rsync: " + b"".join(errors).decode("utf-8", "replace").strip()[-500:])


def run(cfg: Config, request: Request, on_output, on_message, cancel: threading.Event) -> Result:
    """Run a command on the best host. Raises ConfigError for bad input and Cancelled after a cancel."""
    return _Run(cfg, request, on_output, on_message, cancel).go()


def hosts_status(cfg: Config) -> list[dict]:
    metrics = collect_all(cfg.hosts, gpu=True)
    rows = []
    for host in cfg.hosts:
        m = metrics[host.alias]
        row = {"host": host.alias, "online": m.online, "source": m.source, "error": m.error, "tags": sorted(host.tags)}
        if m.online:
            row |= {"score": round(score_host(cfg, host, m, gpu=False), 3), "cpu": round(cpu_busy(host, m), 3), "cores": m.cores,
                    "memory_gb": round(m.mem_total / 2**30, 1), "free_memory_gb": round(m.mem_available / 2**30, 1),
                    "gpus": [asdict(g) for g in m.gpus]}
        rows.append(row)
    return rows

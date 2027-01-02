"""Runs on the other machine. Sent over SSH on every run: standard library only, Python 3.9+.

Frames go both ways over stdin and stdout: one type byte, a 4-byte length, then the payload.

launcher -> runner          runner -> launcher
  R request                   B busy
                              H hello {dir, rsync}
  M file list / commit        W wanted
  f d e file, z end           L setup output
                              A ready
  G go                        O stdout, E stderr
                              X exit
  W wanted (pull)             P pull list
                              f d e file, z end
  h heartbeat                 F failure {error, started}
"""

import ctypes
import hashlib
import json
import os
import queue
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

WINDOWS = os.name == "nt"
HEADER = struct.Struct(">cI")
MAX_FRAME = 128 * 2**20
CHUNK = 2**18
SILENCE_SECONDS = 120
POWERSHELL_KEYWORDS = set("""begin break catch class clean continue data do dynamicparam else elseif end enum exit filter
finally for foreach from function hidden if in param process return static switch throw trap try until using while""".split())
RESERVED = re.compile(r"(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?", re.I)


class RunnerError(Exception):
    pass


class Busy(RunnerError):
    pass


# --- shared with the launcher ---------------------------------------------------------------


def read_frame(stream):
    head = stream.read(HEADER.size)
    if len(head) < HEADER.size:
        return None
    kind, size = HEADER.unpack(head)
    if size > MAX_FRAME:
        raise RunnerError("the connection carried something unexpected; does the SSH login print text?")
    data = stream.read(size)
    return (kind.decode("latin-1"), data) if len(data) == size else None


def write_frame(stream, kind, payload=b""):
    if not isinstance(payload, (bytes, bytearray)):
        payload = json.dumps(payload).encode()
    stream.write(HEADER.pack(kind.encode(), len(payload)) + payload)
    if kind not in ("f", "d", "e"):  # small files travel together; the closing "z" flushes the rest
        stream.flush()


def check_rel(path, windows):
    """Return path if it is a plain relative path with / separators, or raise."""
    parts = path.split("/")
    bad = not path or "\0" in path or any(p in ("", ".", "..") for p in parts)
    if windows:
        bad = bad or any(re.search(r'[<>:"|?*\\\x00-\x1f]', p) or p[-1:] in (" ", ".") or RESERVED.fullmatch(p) for p in parts)
    if bad:
        raise RunnerError(f"unsafe or unsupported path: {path!r}")
    return path


def inside(root, path):
    root, path = os.path.normcase(os.path.realpath(root)), os.path.normcase(os.path.realpath(path))
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def safe_join(root, rel, checked=None):
    """checked is a set of folders already found safe; only share it while no links appear."""
    check_rel(rel, WINDOWS)
    path = Path(root, *rel.split("/"))
    if checked is None or path.parent not in checked:
        if not inside(root, path.parent):
            raise RunnerError(f"path leaves the project through a link: {rel!r}")
        if checked is not None:
            checked.add(path.parent)
    return path


def is_executable(info):
    return bool(info.st_mode & 0o100) and not WINDOWS


def send_file(send, index, path):
    """Send one file as it is now. A file that vanished is reported, not fatal."""
    try:
        with open(path, "rb") as f:
            send("f", {"i": index})
            while True:
                data = f.read(CHUNK)
                if not data:
                    break
                send("d", data)
            send("e", {"ok": True})
    except FileNotFoundError:
        send("f", {"i": index})
        send("e", {"ok": False})
    except PermissionError as e:
        raise RunnerError(f"cannot read {path}: {e.strerror}")


def receive_files(receive, temp, place):
    """Write each incoming file to temp, then call place(index, temp). Returns when the sender is done."""
    while True:
        kind, data = receive("f", "z")
        if kind == "z":
            return
        index = json.loads(data)["i"]
        with open(temp, "wb") as out:
            while True:
                kind, data = receive("d", "e")
                if kind == "e":
                    break
                out.write(data)
        if json.loads(data)["ok"]:
            place(index, temp)
        else:
            os.unlink(temp)


class FileLock:
    """Held until released or the process ends."""

    def __init__(self, path):
        self.file = open(path, "a+b")
        try:
            if WINDOWS:
                import msvcrt

                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise Busy("already in use") from None

    def release(self):
        self.file.close()


def lock_soon(path, seconds=2):
    """A FileLock for a few quick steps that others also do."""
    end = time.monotonic() + seconds
    while True:
        try:
            return FileLock(path)
        except Busy:
            if time.monotonic() > end:
                raise
            time.sleep(0.01)


def shell_argv(name, path, command):
    """Return (argv, extra environment) that runs command in the shell."""
    if name == "powershell":
        # -Command alone turns every failure into exit code 1.
        end = "\n$__ok = $?; if ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }; if (-not $__ok) { exit 1 }"
        return [path, "-NoProfile", "-NonInteractive", "-Command", command + end], {}
    if WINDOWS:
        # Git Bash re-reads quotes and wildcards in its own command line, so the command goes around it.
        return [path, "-c", '__c=$RUNSPARE_COMMAND; unset RUNSPARE_COMMAND; eval "$__c"'], {"RUNSPARE_COMMAND": command}
    return [path, "-c", command], {}


def build_env(path_prepend, extra):
    env = dict(os.environ)
    if path_prepend:
        folders = [os.path.expanduser(p) for p in path_prepend]
        env["PATH"] = os.pathsep.join(folders + [env.get("PATH", os.defpath)])
    env.update(extra)
    return env


class ProcessTree:
    """Kills a process and everything it started."""

    def __init__(self, process):
        self.process, self.job = process, None
        if WINDOWS:
            self._create_job()

    def _create_job(self):
        from ctypes import wintypes

        class Limits(ctypes.Structure):
            _fields_ = [("times", ctypes.c_int64 * 2), ("flags", wintypes.DWORD), ("sizes", ctypes.c_size_t * 2),
                        ("count", wintypes.DWORD), ("affinity", ctypes.c_size_t), ("classes", wintypes.DWORD * 2),
                        ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]

        self.limits = Limits
        k = self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        job = k.CreateJobObjectW(None, None)
        # shortcut: a child started before this line escapes the job; shells take far longer than that to start one.
        if job and self._kill_on_close(job, True) and k.AssignProcessToJobObject(job, int(self.process._handle)):
            self.job = job
        elif job:
            k.CloseHandle(job)

    def _kill_on_close(self, job, on):
        info = self.limits(flags=0x2000 if on else 0)
        return self.kernel.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))

    def kill(self):
        if self.job:
            self.kernel.TerminateJobObject(self.job, 1)
        elif WINDOWS:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.process.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=0x08000000)
        else:
            for sig, wait in ((signal.SIGTERM, 2), (signal.SIGKILL, 0)):
                try:
                    os.killpg(self.process.pid, sig)
                except (ProcessLookupError, PermissionError):
                    return
                end = time.monotonic() + wait
                while time.monotonic() < end and self.process.poll() is None:
                    time.sleep(0.05)

    def release(self):
        """Let processes that were left running on purpose, such as a build daemon, live on."""
        if self.job:
            self._kill_on_close(self.job, False)
            self.kernel.CloseHandle(self.job)
            self.job = None


def run_process(argv, cwd, env, timeout, on_output, stopped=lambda: False, on_start=lambda tree: None):
    """Run to the end and return (exit_code, timed_out). on_output gets ("stdout" or "stderr", bytes)."""
    options = {"creationflags": 0x08000000} if WINDOWS else {"start_new_session": True}
    process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, **options)
    tree = ProcessTree(process)
    on_start(tree)
    last = {"stdout": time.monotonic(), "stderr": time.monotonic()}
    delivering = {"stdout": False, "stderr": False}
    closed = threading.Event()

    def pump(name, pipe):
        while True:
            data = pipe.read1(65536)
            if not data:
                return
            if closed.is_set():
                continue  # keep the pipe empty, so a background process is not blocked by it
            delivering[name] = True
            try:
                on_output(name, data)
            except OSError:
                return  # nobody is listening any more
            finally:
                last[name] = time.monotonic()
                delivering[name] = False

    pumps = {n: threading.Thread(target=pump, args=(n, getattr(process, n)), daemon=True) for n in last}
    for thread in pumps.values():
        thread.start()
    deadline = None if timeout is None else time.monotonic() + timeout
    timed_out = False
    try:
        while True:
            try:
                process.wait(0.1)
                break
            except subprocess.TimeoutExpired:
                timed_out = deadline is not None and time.monotonic() >= deadline
                if timed_out or stopped():
                    tree.kill()
                    process.wait(10)
                    break
        # A background process may keep the pipes open for ever, so stop once they are quiet for a second,
        # and after five in any case, unless the output is still on its way to a slow reader.
        ended = time.monotonic()
        for name, thread in pumps.items():
            while thread.is_alive():
                now = time.monotonic()
                if stopped() or (deadline is not None and now >= deadline):
                    tree.kill()
                    break
                if not delivering[name] and (now - max(last[name], ended) >= 1 or now - ended >= 5):
                    break
                thread.join(0.05)
    except BaseException:
        tree.kill()
        raise
    finally:
        closed.set()
        tree.release()
    code = process.returncode
    return (128 - code if code < 0 else code), timed_out


# --- only on the other machine --------------------------------------------------------------


class Runner:
    def __init__(self, stdin, stdout):
        self.stdin, self.stdout = stdin, stdout
        self.write_lock = threading.Lock()
        self.frames = queue.Queue(64)
        self.seen = time.monotonic()
        self.waiting_for_main = False
        self.lost = threading.Event()
        self.tree = None
        self.started = False

    def send(self, kind, payload=b""):
        if self.lost.is_set():
            threading.Event().wait()  # _watch is ending this process; a killed command must not look finished
        with self.write_lock:
            write_frame(self.stdout, kind, payload)

    def receive(self, *kinds):
        frame = self.frames.get()
        if frame is None:
            raise RunnerError("the launching machine went away")
        if frame[0] not in kinds:
            raise RunnerError(f"expected {kinds}, got {frame[0]!r}")
        return frame

    def receive_json(self, kind):
        return json.loads(self.receive(kind)[1])

    def _read(self):
        try:
            while True:
                frame = read_frame(self.stdin)
                if frame is None:
                    break
                self.seen = time.monotonic()
                if frame[0] != "h":
                    self.waiting_for_main = True
                    self.frames.put(frame)
                    self.seen = time.monotonic()
                    self.waiting_for_main = False
        except (OSError, ValueError, RunnerError):
            pass
        self.lost.set()
        self.frames.put(None)

    def _watch(self):
        """End everything when the launcher is gone, even if the main thread is stuck writing to it."""
        while not self.lost.wait(0.5):
            if not self.waiting_for_main and time.monotonic() - self.seen > SILENCE_SECONDS:
                break
        self.lost.set()
        if self.tree:
            self.tree.kill()
        os._exit(3)

    def main(self):
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._watch, daemon=True).start()
        try:
            self.run(self.receive_json("R"))
        except Busy:
            self.send("B")
        except (RunnerError, OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
            self.send("F", {"error": str(e) or type(e).__name__, "started": self.started})
        # Background processes may still hold our pipes; do not wait for threads reading them.
        sys.stdout.flush()
        os._exit(0)

    def run(self, request):
        if not WINDOWS and os.geteuid() == 0:
            raise RunnerError("refusing to run as root; use a normal user")
        deadline = None if request["timeout"] is None else time.monotonic() + request["timeout"]
        name, inner = request["name"], request["inner"]
        if "/" in name + inner:
            raise RunnerError("bad workspace name")
        base = safe_join(os.path.expanduser(request["workspace_root"]), name)
        base.mkdir(mode=0o700, parents=True, exist_ok=True)  # project files are private to this user
        self.base = base
        lock = FileLock(base / "lock")
        root = Path(os.path.expanduser(request["path"])) if request["path"] else safe_join(base, inner)
        if request["path"]:
            if not root.is_dir():
                raise RunnerError(f"folder does not exist: {root}")
        else:
            root.mkdir(exist_ok=True)
        self.root = root
        self.env = build_env(request["path_prepend"], request["env"])
        self.shell = (request["shell"], os.path.expanduser(request["shell_path"]))
        self.send("H", {"dir": str(root), "rsync": bool(shutil.which("rsync"))})

        if request["mode"] == "files":
            self.sync_files(self.receive_json("M"))
        elif request["mode"] == "git":
            self.sync_git(self.receive_json("M"))
        if request["setup"]:
            self.setup(request["setup"], request["setup_inputs"], deadline)
        cwd = safe_join(root, request["subdir"]) if request["subdir"] else root
        if not cwd.is_dir():
            if request["mode"] != "none" or request["path"]:
                raise RunnerError(f"folder does not exist on this machine: {cwd}")
            cwd.mkdir(parents=True)
        self.check_program(request["program"], cwd)
        left = self.time_left(deadline)
        self.send("A")
        self.receive("G")

        argv, extra = shell_argv(*self.shell, request["command"])
        outputs = {"stdout": "O", "stderr": "E"}
        code, timed_out = run_process(argv, cwd, {**self.env, **extra}, left, lambda n, d: self.send(outputs[n], d),
                                      self.lost.is_set, self.command_started)
        self.tree = None
        self.send("X", {"code": code, "timed_out": timed_out})
        if request["pull"] and not timed_out:
            self.pull(request["pull"])
        lock.release()

    def command_started(self, tree):
        self.tree, self.started = tree, True

    def setup_started(self, tree):
        self.tree = tree

    def time_left(self, deadline):
        if deadline is None:
            return None
        left = deadline - time.monotonic()
        if left <= 0:
            raise RunnerError("the timeout passed before the command could start")
        return left

    def check_program(self, program, cwd):
        if not program or shutil.which(program, path=self.env.get("PATH")):
            return
        name, path = self.shell
        if name == "powershell" and program.lower() in POWERSHELL_KEYWORDS:
            return
        ask = f"$null = Get-Command {program} -ErrorAction Stop" if name == "powershell" else f"command -v {program}"
        argv, extra = shell_argv(name, path, ask)
        if run_process(argv, cwd, {**self.env, **extra}, 20, lambda n, d: None, self.lost.is_set, self.setup_started)[0]:
            raise RunnerError(f"program not found: {program}")

    # files

    def _save(self, name, value):
        temp = self.base / (name + ".new")
        temp.write_text(json.dumps(value), encoding="utf-8")
        os.replace(temp, self.base / name)

    def _load(self, name):
        try:
            return json.loads((self.base / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _on_disk(self, path):
        try:
            info = os.lstat(path)
            return [info.st_size, info.st_mtime_ns]
        except OSError:
            return None

    def sync_files(self, entries):
        """entries: [path, size, mtime_ns, executable, link target or null]."""
        seen = {}
        for path, *_ in entries:
            check_rel(path, WINDOWS)
            key = path.casefold() if WINDOWS or sys.platform == "darwin" else path
            if seen.setdefault(key, path) != path:
                raise RunnerError(f"this machine cannot hold both {seen[key]!r} and {path!r}: they differ only by case")
        # {path: [what was sent, state on this disk afterwards]}. Either one changing means sending again.
        old = self._load("manifest.json")
        names = {e[0] for e in entries}
        for path in [p for p in old if p not in names]:
            self.remove(path)
        new, wanted, checked = {}, [], set()
        for i, (path, *source) in enumerate(entries):
            before = old.get(path)
            disk = self._on_disk(safe_join(self.root, path, checked))
            if before and before[0] == source and before[1] == disk and disk:
                new[path] = before
            else:
                new[path] = [source, None]
                wanted.append(i)
        self._save("manifest.json", new)
        self.send("W", wanted)

        def place(i, temp):
            path, _, mtime, executable, link = entries[i]
            target = safe_join(self.root, path, checked)
            target.parent.mkdir(parents=True, exist_ok=True)
            if link is not None:
                aim = os.path.normpath(os.path.join(os.path.dirname(path), link))
                if os.path.isabs(link) or aim.split(os.sep)[0] == "..":
                    raise RunnerError(f"link leaves the project: {path!r}")
                os.unlink(temp)
                os.symlink(link, temp)
                checked.clear()
            else:
                os.chmod(temp, 0o755 if executable else 0o644)
                os.utime(temp, ns=(mtime, mtime))
            os.replace(temp, target)

        receive_files(self.receive, self.base / "incoming", place)
        checked.clear()
        for i in wanted:
            path, size, mtime, _, link = entries[i]
            disk = self._on_disk(safe_join(self.root, path, checked))
            # Anything that did not arrive as announced stays unconfirmed, so the next sync sends it again.
            if disk and (link is not None or (disk[0] == size and abs(disk[1] - mtime) < 2 * 10**9)):
                new[path][1] = disk
        self._save("manifest.json", new)

    def remove(self, path):
        target = safe_join(self.root, path)
        if target.is_symlink() or target.is_file():
            target.unlink()
        folder = target.parent
        while folder != self.root:
            try:
                folder.rmdir()  # only works when empty
            except OSError:
                return
            folder = folder.parent

    def git(self, *args, check=True):
        done = subprocess.run(["git", "-C", str(self.root), *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=self.env)
        if check and done.returncode:
            raise RunnerError(f"git {args[0]}: " + done.stderr.decode("utf-8", "replace").strip())
        return done.stdout.decode().strip() if done.returncode == 0 else None

    def sync_git(self, commit):
        if not (self.root / ".git").is_dir():
            self.git("init", "-q")
        self.send("W", self.git("rev-parse", "-q", "--verify", "HEAD", check=False))
        bundle = self.base / "incoming"
        receive_files(self.receive, bundle, lambda i, temp: self.git("fetch", "-q", "--no-tags", str(temp), "HEAD"))
        self.git("checkout", "-q", "--force", "--detach", commit)

    def setup(self, command, inputs, deadline):
        digest = hashlib.sha256(json.dumps([command, self.shell]).encode())
        for name in inputs:
            path = safe_join(self.root, name)
            digest.update(json.dumps(name).encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest() if path.is_file() else b"missing")
        key = digest.hexdigest()
        if self._load("setup.json") == key:
            return
        self._save("setup.json", "")
        self.send("L", f"setup: {command}\n".encode())
        argv, extra = shell_argv(*self.shell, command)
        recent = [b""]

        def show(name, data):
            self.send("L", data)
            recent[0] = (recent[0] + data)[-1000:]

        code, timed_out = run_process(argv, self.root, {**self.env, **extra}, self.time_left(deadline), show,
                                      self.lost.is_set, self.setup_started)
        if timed_out or code:
            end = recent[0].decode("utf-8", "replace").strip()
            raise RunnerError("the setup step " + ("timed out" if timed_out else f"failed with exit code {code}")
                              + (f"; it printed: {end}" if end else ""))
        self._save("setup.json", key)

    def pull(self, wanted_paths):
        files, missing, links = [], [], 0

        def add(path):
            info = os.stat(path)
            rel = os.path.relpath(path, self.root).replace(os.sep, "/")
            files.append([rel, info.st_size, info.st_mtime_ns, is_executable(info)])

        for rel in wanted_paths:
            top = safe_join(self.root, rel)
            if not inside(self.root, top):
                raise RunnerError(f"path leaves the project through a link: {rel!r}")
            if top.is_file():
                add(top)
            elif not top.is_dir():
                missing.append(rel)
            for folder, dirs, names in os.walk(top):
                dirs[:] = [d for d in dirs if d.lower() != ".git" and not os.path.islink(os.path.join(folder, d))]
                for n in names:
                    path = os.path.join(folder, n)
                    if os.path.islink(path):
                        links += 1
                    elif os.path.isfile(path):
                        add(path)
        self.send("P", {"files": files, "missing": missing, "links": links})
        for i in self.receive_json("W"):
            send_file(self.send, i, self.root / files[i][0])
        self.send("z")


if __name__ == "__main__":
    Runner(sys.stdin.buffer, sys.stdout.buffer).main()

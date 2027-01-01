"""Decide which project files to send, and send them."""

import fnmatch
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

from .config import PROJECT_FILE, ConfigError, Project, state_dir
from .runner import RunnerError, check_rel, is_executable, send_file

DEFAULT_EXCLUDES = (".git", "node_modules", "build", ".venv", "__pycache__")
MAX_SEND = 2 * 2**30


@dataclass(frozen=True)
class Entry:
    path: str
    size: int
    mtime_ns: int
    exe: bool
    link: str | None = None


def find_root(cwd: Path) -> Path:
    cwd = Path(os.path.realpath(cwd))
    for folder in (cwd, *cwd.parents):
        if (folder / PROJECT_FILE).exists() or (folder / ".git").exists():
            return folder
    return cwd


def workspace_name(root: Path, create: bool = True) -> tuple[str, str]:
    """(unique folder, plain project folder inside it). Unique per launching machine and project path."""
    id_file = state_dir() / "machine-id"
    if create and not id_file.exists():
        state_dir().mkdir(parents=True, exist_ok=True)
        try:
            with open(id_file, "x") as f:
                f.write(uuid.uuid4().hex)
        except FileExistsError:
            pass
    inner = re.sub(r"[^A-Za-z0-9_-]", "_", root.name)[:40] or "project"
    machine = id_file.read_text() if id_file.exists() else ""
    digest = hashlib.sha256(f"{machine}\n{os.path.normcase(root)}".encode("utf-8", "surrogateescape"))
    return f"{inner}-{digest.hexdigest()[:12]}", inner


def _git(root: Path, *args) -> bytes | None:
    try:
        done = subprocess.run(["git", "-C", str(root), *args], stdin=subprocess.DEVNULL, capture_output=True)
    except FileNotFoundError:
        return None
    return done.stdout if done.returncode == 0 else None


def _names(output: bytes) -> list[str]:
    return [os.fsdecode(n) for n in output.split(b"\0") if n]


def _matches(path: str, patterns) -> bool:
    """A pattern matches a file or any folder above it. One with a slash is anchored at the root."""
    parts = path.split("/")
    for pattern in patterns:
        anchored = "/" in pattern.rstrip("/")
        pattern = pattern.strip("/")
        for i in range(len(parts)):
            if fnmatch.fnmatchcase("/".join(parts[: i + 1]) if anchored else parts[i], pattern):
                return True
    return False


def _walk(root: Path, excludes):
    for folder, dirs, names in os.walk(root):
        prefix = os.path.relpath(folder, root).replace(os.sep, "/")
        prefix = "" if prefix == "." else prefix + "/"
        linked = [d for d in dirs if os.path.islink(os.path.join(folder, d))]
        dirs[:] = sorted(d for d in dirs if d not in linked and not _matches(prefix + d, excludes))
        for name in sorted(names + linked):
            if not _matches(prefix + name, excludes):
                yield prefix + name


def _has_shebang(path: Path) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(2) == b"#!"
    except OSError:
        return False


def list_files(root: Path, project: Project, target_os: str) -> tuple[list[Entry], list[str]]:
    home = Path.home().resolve()
    if root == Path(root.anchor) or root.resolve() == home or root.resolve() in home.parents:
        raise ConfigError(f"refusing to copy {root}: run this inside a project folder")
    warnings = []
    defaults = [d for d in DEFAULT_EXCLUDES if d == ".git" or d not in project.include]
    staged = None
    if any((folder / ".git").exists() for folder in (root, *root.parents)):
        # The project may be one folder of a larger repository. If that repository ignores the whole folder, its
        # rules say nothing useful about the files inside.
        if (root / ".git").exists() or _git(root, "check-ignore", "-q", ".") is None:
            staged = _git(root, "ls-files", "-s", "-z")
            if staged is None:
                warnings.append("git could not list this project, so .gitignore is not used")
    git_exe = {}
    if staged is None:
        found = list(_walk(root, defaults))
    else:
        for line in _names(staged):
            info, name = line.split("\t", 1)
            git_exe[name] = info.startswith("100755")
        new = _names(_git(root, "ls-files", "-o", "--exclude-standard", "-z") or b"")
        ignored = _names(_git(root, "ls-files", "-o", "-i", "--exclude-standard", "--directory", "-z") or b"")
        found = [*git_exe, *(n for n in new if not _matches(n, defaults))]
        for name in ignored:
            # git names a fully ignored folder once, with a slash at the end
            inside = [name + n for n in _walk(root / name, [".git"])] if name.endswith("/") and project.include else [name]
            found += [n for n in inside if not n.endswith("/") and _matches(n, project.include)]
        skipped = [n for n in ignored if n.rsplit("/", 1)[-1].startswith(".env") and n not in found]
        if skipped:
            warnings.append(f"not sent because git ignores it: {', '.join(skipped)} (add it to \"include\" in {PROJECT_FILE} to send it)")

    entries = []
    for name in dict.fromkeys(found):
        if _matches(name, project.exclude):
            continue
        path = root / name
        try:
            info = os.lstat(path)
        except OSError:
            continue  # deleted but still tracked
        link = None
        if stat.S_ISLNK(info.st_mode):
            link = os.readlink(path).replace(os.sep, "/")
            aim = os.path.normpath(os.path.join(os.path.dirname(name), link))
            if target_os == "windows" or os.name == "nt":
                warnings.append(f"link not sent: {name}")
                continue
            if os.path.isabs(link) or aim.split(os.sep)[0] == "..":
                warnings.append(f"link to outside the project not sent: {name}")
                continue
        elif stat.S_ISDIR(info.st_mode):
            warnings.append(f"not sent, because it is a git repository of its own: {name.rstrip('/')}")
            continue
        elif not stat.S_ISREG(info.st_mode):
            continue  # sockets, devices
        try:
            check_rel(name, target_os == "windows")
        except RunnerError as e:
            raise ConfigError(f"{e} on {target_os}; exclude it in {PROJECT_FILE}") from None
        # Windows has no executable bit, so ask git, then look for a script's first line.
        exe = is_executable(info) if os.name != "nt" else git_exe[name] if name in git_exe else _has_shebang(path)
        entries.append(Entry(name, info.st_size, info.st_mtime_ns, exe, link))
    return entries, warnings


def send_files(session, root: Path, entries: list[Entry], copy=None) -> list[str]:
    """Send what the other side lacks. copy(names) replaces our own transfer, for rsync."""
    session.send("M", [[e.path, e.size, e.mtime_ns, e.exe, e.link] for e in entries])
    wanted = json.loads(session.receive("W")[1])
    size = sum(entries[i].size for i in wanted)
    if size > MAX_SEND:
        raise RunnerError(f"{size / 2**30:.1f} GB to send is over the {MAX_SEND / 2**30:.0f} GB limit; "
                          f"add large folders to \"exclude\" in {PROJECT_FILE}, or use another sync mode")
    names = [entries[i].path for i in wanted]
    if copy and names:
        copy(names)
    elif names:
        for i in wanted:
            if entries[i].link is None:
                send_file(session.send, i, root / entries[i].path)
            else:
                session.send("f", {"i": i})
                session.send("e", {"ok": True})
    session.send("z")
    return names


def clean_commit(root: Path) -> str:
    """The current commit, if sending only that commit loses nothing."""
    status = _git(root, "status", "--porcelain")
    commit = _git(root, "rev-parse", "-q", "--verify", "HEAD")
    if status is None or commit is None:
        raise ConfigError(f"git sync needs a git project with at least one commit: {root}")
    if status.strip():
        raise ConfigError("git sync sends only committed work; commit or stash your changes first")
    if (_git(root, "rev-parse", "--show-prefix") or b"").strip():
        raise ConfigError("git sync works on a whole repository, and this project is one folder of a larger one")
    if (root / ".gitmodules").exists():
        raise ConfigError("git sync does not support submodules")
    if _git(root, "grep", "-q", "filter=lfs", "HEAD", "--", ".gitattributes", "**/.gitattributes") is not None:
        raise ConfigError("git sync does not support Git LFS")
    if (_git(root, "rev-parse", "--is-shallow-repository") or b"").strip() == b"true":
        raise ConfigError("git sync does not support shallow clones")
    return commit.decode().strip()


def send_commit(session, root: Path, commit: str) -> None:
    session.send("M", commit)
    have = json.loads(session.receive("W")[1])
    if have and _git(root, "cat-file", "-e", have + "^{commit}") is None:
        have = None
    if not have or _git(root, "merge-base", "--is-ancestor", commit, have) is None:
        with tempfile.TemporaryDirectory() as folder:
            bundle = Path(folder, "bundle")
            # A bundle only reads the repository, so nothing local changes.
            if _git(root, "bundle", "create", "-q", str(bundle), "HEAD", *(["^" + have] if have else [])) is None:
                raise RunnerError("git could not pack the commits to send")
            send_file(session.send, 0, bundle)
    session.send("z")

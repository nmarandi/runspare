import json
import os
import subprocess
import sys

import pytest

from smart_run import files
from smart_run.config import OSES, ConfigError, Project
from smart_run.files import find_root, list_files, workspace_name
from smart_run.runner import RunnerError
from smart_run.session import StartFailure

from conftest import OS
from test_runner import py, remote  # noqa: F401  (fixture)


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "my proj"
    root.mkdir()
    (root / "a.txt").write_text("one")
    (root / "sub").mkdir()
    (root / "sub" / "b.txt").write_text("two")
    return root


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


def names(root, project=Project(), target=OS):
    return sorted(e.path for e in list_files(root, project, target)[0])


@pytest.fixture
def push(remote, project):
    """Sync the project and run a command; returns (names sent, remote tree)."""

    def go(words=None, settings=Project(), root=project, **request):
        entries, _ = list_files(root, settings, OS)
        sent = []

        def sync(session, folder):
            sent.extend(files.send_files(session, root, entries))

        outcome = remote(words or py("1"), sync=sync, mode="files", **request)
        tree = {p.relative_to(remote.root).as_posix(): p.read_bytes() for p in remote.root.rglob("*") if p.is_file()}
        return sorted(sent), tree, outcome

    return go


def test_add_change_delete(push, project):
    assert push()[:2] == (["a.txt", "sub/b.txt"], {"a.txt": b"one", "sub/b.txt": b"two"})
    assert push()[0] == []
    (project / "a.txt").write_text("changed")
    (project / "c.txt").write_text("new")
    (project / "sub" / "b.txt").unlink()
    (project / "sub").rmdir()
    sent, tree, _ = push()
    assert sent == ["a.txt", "c.txt"]
    assert tree == {"a.txt": b"changed", "c.txt": b"new"}


def test_build_output_survives_and_remote_edits_are_repaired(push):
    _, tree, _ = push(py("open('out.bin','w').write('built'); open('a.txt','w').write('remote edit')"))
    assert tree["out.bin"] == b"built" and tree["a.txt"] == b"remote edit"
    sent, tree, _ = push()
    assert sent == ["a.txt"]
    assert tree["a.txt"] == b"one" and tree["out.bin"] == b"built"


def test_output_in_a_folder_deleted_locally_survives(push, project):
    push(py("open('sub/out.bin','w').write('built')"))
    (project / "sub" / "b.txt").unlink()
    tree = push()[1]
    assert "sub/b.txt" not in tree and tree["sub/out.bin"] == b"built"


def test_file_becomes_folder_and_back(push, project):
    push()
    (project / "a.txt").unlink()
    (project / "a.txt").mkdir()
    (project / "a.txt" / "x").write_text("in")
    assert "a.txt/x" in push()[1]
    (project / "a.txt" / "x").unlink()
    (project / "a.txt").rmdir()
    (project / "a.txt").write_text("file")
    assert push()[1]["a.txt"] == b"file"


def test_modification_time_is_kept(push, project, remote):
    os.utime(project / "a.txt", ns=(10**18, 10**18))
    push()
    assert abs((remote.root / "a.txt").stat().st_mtime_ns - 10**18) < 10**6


def test_odd_names(push, project):
    odd = ["-rf", "with space", "ünï 漢 😀.txt", "'quote$x`"] + (["new\nline", 'dou"ble', "back\\slash"] if OS == "linux" else [])
    for name in odd:
        (project / name).write_text(name, encoding="utf-8")
    tree = push()[1]
    for name in odd:
        assert tree[name] == name.encode()


def test_file_vanishes_while_sending(push, project, monkeypatch):
    real = files.send_file

    def vanish(send, index, path):
        if path.name == "a.txt":
            path.unlink()
        real(send, index, path)

    with monkeypatch.context() as patch:
        patch.setattr(files, "send_file", vanish)
        _, tree, outcome = push()
    assert outcome.exit_code == 0 and "a.txt" not in tree
    (project / "a.txt").write_text("back")
    assert push()[1]["a.txt"] == b"back"


def test_default_excludes_without_git(project):
    for folder in ("node_modules", "build", ".venv", "sub/__pycache__"):
        (project / folder).mkdir()
        (project / folder / "x").write_text("x")
    assert names(project) == ["a.txt", "sub/b.txt"]
    assert "build/x" in names(project, Project(include=("build",)))
    assert names(project, Project(exclude=("*.txt",))) == []
    assert names(project, Project(exclude=("sub/",))) == ["a.txt"]
    assert names(project, Project(exclude=("/b.txt",))) == ["a.txt", "sub/b.txt"]


def test_git_project(project):
    git(project, "init", "-q")
    (project / "build").mkdir()
    (project / "build" / "tracked.txt").write_text("source")
    git(project, "add", "-A")
    (project / ".gitignore").write_text("dist/\n.env\n")
    (project / ".env").write_text("SECRET")
    (project / "dist").mkdir()
    (project / "dist" / "old.js").write_text("old")
    (project / "node_modules").mkdir()
    (project / "node_modules" / "x").write_text("x")
    (project / "new.txt").write_text("new")
    (project / "sub" / "b.txt").unlink()  # tracked but gone
    got, warnings = list_files(project, Project(), OS)
    assert sorted(e.path for e in got) == [".gitignore", "a.txt", "build/tracked.txt", "new.txt"]
    assert any(".env" in w for w in warnings)
    got, warnings = list_files(project, Project(include=(".env",), exclude=("build",)), OS)
    assert sorted(e.path for e in got) == [".env", ".gitignore", "a.txt", "new.txt"]
    assert not any(".env" in w for w in warnings)


def test_executable_bit_from_git_or_shebang(project):
    git(project, "init", "-q")
    (project / "tool").write_text("plain")
    git(project, "add", "-A")
    git(project, "update-index", "--chmod=+x", "tool")
    if os.name != "nt":
        (project / "tool").chmod(0o755)
    (project / "script").write_text("#!/bin/sh\n")
    got = {e.path: e.exe for e in list_files(project, Project(), OS)[0]}
    assert got["tool"] and not got["a.txt"]
    assert got["script"] == (os.name == "nt")


def test_links(project):
    try:
        (project / "ln").symlink_to("a.txt")
        (project / "out").symlink_to(project.parent)
    except OSError:
        pytest.skip("this account cannot create symbolic links")
    got, warnings = list_files(project, Project(), "linux")
    assert [e.link for e in got if e.path == "ln"] == ([] if os.name == "nt" else ["a.txt"])
    assert "out" not in {e.path for e in got} and any("out" in w for w in warnings)
    got, warnings = list_files(project, Project(), "windows")
    assert "ln" not in {e.path for e in got} and any("ln" in w for w in warnings)


def test_find_root(project, tmp_path):
    assert find_root(project / "sub") == project / "sub"
    (project / ".smart-run.json").write_text("{}")
    assert find_root(project / "sub") == project


def test_dangerous_roots_are_refused(home, monkeypatch):
    for root in (home, home.parent, type(home)(home.anchor)):
        with pytest.raises(ConfigError, match="refus"):
            list_files(root, Project(), OS)


def test_size_limit(push, project, monkeypatch):
    monkeypatch.setattr(files, "MAX_SEND", 5)
    with pytest.raises(StartFailure, match="exclude"):
        push()


@pytest.mark.parametrize("path", ["../evil", "/evil", "a/../../evil", "sub/../x", ""])
def test_runner_rejects_hostile_lists(remote, path):
    def sync(session, folder):
        session.send("M", [[path, 1, 1, False, None]])
        session.receive("W")

    with pytest.raises(StartFailure, match="path"):
        remote(py("1"), sync=sync, mode="files")


@pytest.mark.skipif(OS == "linux", reason="needs a file system that ignores case")
def test_names_differing_by_case(remote):
    def sync(session, folder):
        session.send("M", [["A", 1, 1, False, None], ["a", 1, 1, False, None]])
        session.receive("W")

    with pytest.raises(StartFailure, match="only by case"):
        remote(py("1"), sync=sync, mode="files")


def test_workspace_names(tmp_path):
    a, b = workspace_name(tmp_path / "x y!"), workspace_name(tmp_path / "other" / "x y!")
    assert a != b and a == workspace_name(tmp_path / "x y!")
    assert a[1] == "x_y_" and a[0].startswith("x_y_-") and len(a[0]) == len("x_y_-") + 12


@pytest.fixture
def repo(project):
    git(project, "init", "-q")
    git(project, "add", "-A")
    git(project, "commit", "-qm", "1")
    return project


def push_git(remote, repo, words=None):
    def sync(session, folder):
        files.send_commit(session, repo, files.clean_commit(repo))

    remote(words or py("1"), sync=sync, mode="git")
    return {p.name for p in remote.root.iterdir()} - {".git"}


def test_git_mode(remote, repo):
    before = git(repo, "for-each-ref"), (repo / ".git" / "HEAD").read_text()
    assert push_git(remote, repo, py("open('out','w')")) == {"a.txt", "sub", "out"}
    assert push_git(remote, repo) == {"a.txt", "sub", "out"}
    (repo / "a.txt").unlink()
    (repo / "n.txt").write_text("n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "2")
    assert push_git(remote, repo) == {"n.txt", "sub", "out"}
    assert git(remote.root, "rev-parse", "HEAD") == git(repo, "rev-parse", "HEAD")
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    assert push_git(remote, repo) == {"a.txt", "sub", "out"}
    git(repo, "commit", "-q", "--amend", "-m", "rewritten")
    push_git(remote, repo)
    assert git(remote.root, "rev-parse", "HEAD") == git(repo, "rev-parse", "HEAD")
    assert (git(repo, "for-each-ref").split("\n")[0].split()[1:], (repo / ".git" / "HEAD").read_text()) == (before[0].split()[1:], before[1])


def test_git_mode_refusals(repo, tmp_path):
    (repo / "x").write_text("untracked")
    with pytest.raises(ConfigError, match="commit"):
        files.clean_commit(repo)
    (repo / "x").unlink()
    for name, text, word in ((".gitmodules", "", "submodules"), (".gitattributes", "*.bin filter=lfs\n", "LFS")):
        (repo / name).write_text(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", name)
        with pytest.raises(ConfigError, match=word):
            files.clean_commit(repo)
        (repo / name).unlink()
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "undo")
    with pytest.raises(ConfigError, match="git"):
        files.clean_commit(tmp_path)

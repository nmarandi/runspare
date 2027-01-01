import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from smart_run.config import ConfigError
from smart_run.runner import run_process, shell_argv
from smart_run.shells import first_program, join_words


def find_shells():
    found = {}
    if os.name == "nt":
        git = shutil.which("git")
        bash = [p / "bin" / "bash.exe" for p in Path(git or "x").parents if (p / "git-bash.exe").exists()]
        assert bash, "these tests need Git for Windows"
        found["bash"] = str(bash[0])
        found["powershell"] = "powershell"
    else:
        found = {n: p for n in ("bash", "sh", "zsh") if (p := shutil.which(n))}
    return found


SHELLS = find_shells()
HOSTILE = ["a b", "'", "$(echo pwned)", "`echo pwned`", "%PATH%", ";", "&", "&& exit 9", "|", ">x", "*", "~", "!x", "$HOME",
           "line\nbreak", "tail\\", "C:\\dir\\", "é ü 漢 😀", "", "-c", "#x", "{a,b}", "@file", "\u2019; exit 9; \u2019"]
QUOTES = ['"', 'a"b c', '\\"', '"; exit 9; "']


def run(shell, command):
    out = {"stdout": b"", "stderr": b""}
    argv, extra = shell_argv(shell, SHELLS[shell], command)

    def collect(name, data):
        out[name] += data

    code, _ = run_process(argv, None, {**os.environ, **extra}, 60, collect)
    return code, out["stdout"], out["stderr"]


@pytest.mark.parametrize("shell", SHELLS)
def test_hostile_words_arrive_unchanged(shell):
    words = HOSTILE + ([] if shell == "powershell" else QUOTES)
    if shell == "powershell":
        words = [w for w in words if w]  # PowerShell 5.1 drops empty words
        words = [w for w in words if not (w.endswith("\\") and " " in w)]
    code, out, err = run(shell, join_words([sys.executable, "-c", "import sys,json;print(json.dumps(sys.argv[1:]))", *words], shell))
    assert code == 0, err
    assert json.loads(out) == words


@pytest.mark.parametrize("shell", SHELLS)
def test_exit_codes(shell):
    assert run(shell, join_words([sys.executable, "-c", "raise SystemExit(7)"], shell))[0] == 7
    assert run(shell, "exit 3")[0] == 3
    assert run(shell, "echo fine")[0] == 0


@pytest.mark.parametrize("shell", [s for s in SHELLS if s != "powershell"])
def test_shell_strings_keep_their_meaning(shell):
    code, out, _ = run(shell, "x='a  b'; echo \"$x\" | cat && false || echo \"c:\\\\d $((1+1))\"; echo ${SMART_RUN_COMMAND-unset}")
    assert (code, out) == (0, b"a  b\nc:\\d 2\nunset\n")


def test_powershell_refuses_double_quotes():
    with pytest.raises(ConfigError, match="-c"):
        join_words(["echo", 'a"b'], "powershell")


@pytest.mark.parametrize("command, word", [("npm run build", "npm"), ("FOO=1 make", None), ("./x", None), ("$(x)", None), ("", None), ("g++ a.c", "g++"), ("a;b", None)])
def test_first_program(command, word):
    assert first_program(command) == word


def test_run_does_not_read_our_stdin():
    assert run(next(iter(SHELLS)), join_words([sys.executable, "-c", "import sys;print(len(sys.stdin.read()))"], next(iter(SHELLS))))[1].strip() == b"0"

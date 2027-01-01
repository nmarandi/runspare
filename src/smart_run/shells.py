"""Turn a list of words into one command line for a shell."""

import re
import shlex

from .config import ConfigError

PLAIN_PROGRAM = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*")


def join_words(words: list[str], shell: str) -> str:
    if any("\0" in w for w in words):
        raise ConfigError("a command cannot contain a NUL character")
    if shell != "powershell":
        return shlex.join(words)
    if any('"' in w for w in words):
        raise ConfigError('Windows PowerShell passes words containing " on wrongly; use -c with a PowerShell command instead')
    return "& " + " ".join("'" + re.sub("(['\u2018\u2019\u201a\u201b])", r"\1\1", w) + "'" for w in words)


def first_program(command: str) -> str | None:
    """The command's program name when it is a plain word, so a host can check it exists."""
    word = (command.split() or [""])[0]
    return word if PLAIN_PROGRAM.fullmatch(word) else None

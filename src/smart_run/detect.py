"""Describe this machine as JSON. Sent to hosts by init and doctor: standard library only, Python 3.9+."""

import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

SYSTEM_PATHS = {"/usr/local/bin", "/usr/bin", "/bin", "/usr/local/sbin", "/usr/sbin", "/sbin"}


def _windows_shells():
    shells = {}
    git = shutil.which("git")
    folders = list(Path(git).parents) if git else []
    for variable in ("ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(variable)
        if base:
            folders += [Path(base, "Git"), Path(base, "Programs", "Git")]
    for folder in folders:
        # Not any bash.exe: the one in System32 opens WSL.
        if (folder / "git-bash.exe").exists() and (folder / "bin" / "bash.exe").exists():
            shells["bash"] = str(folder / "bin" / "bash.exe")
            break
    powershell = shutil.which("powershell")
    if powershell:
        shells["powershell"] = powershell
    return shells


def _login_path():
    """Folders the user's own terminal has on PATH beyond the system ones."""
    shell = os.environ.get("SHELL", "")
    if not os.path.exists(shell):
        return []
    try:
        out = subprocess.run([shell, "-lic", 'printf "\\n@@%s\\n" "$PATH"'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=10, start_new_session=True).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return []
    lines = [x[2:] for x in out.splitlines() if x.startswith("@@")]
    folders = lines[-1].split(":") if lines else []
    return [f for f in dict.fromkeys(folders) if f.startswith("/") and f not in SYSTEM_PATHS and os.path.isdir(f)]


def detect():
    windows = os.name == "nt"
    return {
        "os": "windows" if windows else "macos" if sys.platform == "darwin" else "linux",
        "python": list(sys.version_info[:3]),
        "cores": os.cpu_count(),
        "shells": _windows_shells() if windows else {s: p for s in ("bash", "sh", "zsh") for p in [shutil.which(s)] if p},
        "path": [] if windows else _login_path(),
        "rsync": bool(shutil.which("rsync")),
        "admin": bool(ctypes.windll.shell32.IsUserAnAdmin()) if windows else os.geteuid() == 0,
        "time": time.time(),
    }


if __name__ == "__main__":
    print(json.dumps(detect()))

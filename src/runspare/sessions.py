"""Which agent session started a run, and what that session is called."""

import json
import os
import re
from pathlib import Path

# Agents that tell the programs they start which session they belong to.
AGENTS = {"Claude Code": "CLAUDE_CODE_SESSION_ID", "Codex": "CODEX_THREAD_ID"}
TAIL = 256 * 1024  # Claude Code repeats the title near the end of the file, which can be over 1 GB


def current() -> dict:
    """What to save with a run. Empty when a person typed the command."""
    for agent, name in AGENTS.items():
        if re.fullmatch(r"[\w-]{1,80}", value := os.environ.get(name, "")):
            return {"agent": agent, "session": value}
    return {}


def title(agent: str, session: str) -> str:
    """The session's name in Claude Code, or else the agent and the start of the id."""
    found = None
    if agent == "Claude Code" and re.fullmatch(r"[\w-]{1,80}", session):  # never let a saved id reach other files
        folder = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
        try:
            path = max(folder.glob(f"*/{session}.jsonl"), key=lambda p: p.stat().st_mtime, default=None)
            found = path and _last_title(path)
        except OSError:
            pass
    return found or f"{agent} {session[:8]}"


def _last_title(path: Path) -> str | None:
    with open(path, "rb") as f:
        f.seek(max(0, path.stat().st_size - TAIL))
        lines = f.read().splitlines()
    for line in reversed(lines):
        if b'"custom-title"' in line:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("type") == "custom-title" and isinstance(row.get("customTitle"), str):
                return row["customTitle"]
    return None

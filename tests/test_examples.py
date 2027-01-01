import json
import re
import tomllib
from pathlib import Path

from runspare.config import load_config, load_project
from runspare.files import DEFAULT_EXCLUDES

ROOT = Path(__file__).parent.parent


def test_our_own_examples_load(tmp_path):
    cfg = load_config(ROOT / "examples" / "hosts.example.json")
    assert [h.alias for h in cfg.hosts] == ["local", "desktop", "attic"]
    (tmp_path / ".runspare.json").write_bytes((ROOT / "examples" / "project.runspare.json").read_bytes())
    assert load_project(tmp_path).setup == "npm ci"


def test_agent_examples_start_the_server():
    for name in ("claude-code.mcp.json", "claude_desktop_config.json", "antigravity.mcp_config.json"):
        entry = json.loads((ROOT / "examples" / name).read_text())["mcpServers"]["runspare"]
        assert [entry["command"], *entry["args"]] == ["runspare", "mcp"]
    entry = tomllib.loads((ROOT / "examples" / "codex.config.toml").read_text())["mcp_servers"]["runspare"]
    assert [entry["command"], *entry["args"]] == ["runspare", "mcp"]


def test_stignore_matches_the_default_excludes():
    lines = (ROOT / "examples" / "stignore").read_text().splitlines()
    assert tuple(x for x in lines if not x.startswith("//")) == DEFAULT_EXCLUDES


def test_links_in_the_docs_exist():
    for page in [ROOT / "README.md", *(ROOT / "docs").glob("*.md")]:
        for target in re.findall(r"\]\(([^)#]+)[^)]*\)", page.read_text(encoding="utf-8")):
            assert target.startswith("https://") or (page.parent / target).exists(), f"{page.name}: {target}"

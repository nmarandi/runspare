# Connect your agent

Every agent can use the `smart-run` command as it is. The MCP server gives the same thing as tools:

- `get_hosts_status`: load and score of each machine
- `run_on_best_host`: choose, run, and return output and exit code
- `run_on_host`: the same on a machine you name

In either case, copy [the routing rule](../examples/CLAUDE.md) into your `CLAUDE.md` or `AGENTS.md`, so the agent knows
which commands to send.

**Time limits matter.** A tool call lasts as long as the command. If the agent gives up first, the command may be
stopped or keep running, depending on the agent. While it runs, asking for the same command again is refused. The
examples allow one hour; `run_on_best_host` itself stops after 600 seconds unless `timeout` says otherwise.

If an app cannot find `smart-run`, use its full path, which `which smart-run` or `where smart-run` prints.

## Claude Code

For all your projects:

```sh
claude mcp add --transport stdio --scope user smart-run -- smart-run mcp
```

For one project, save [this](../examples/claude-code.mcp.json) as `.mcp.json` in it. `timeout` is in milliseconds.
Claude Code also ends a call after 30 minutes of silence, but the server reports progress every 10 seconds.
([source](https://code.claude.com/docs/en/mcp))

## Claude Desktop

Settings > Developer > Edit Config, then add [this](../examples/claude_desktop_config.json) and restart the app. The file is
`%APPDATA%\Claude\claude_desktop_config.json` on Windows and
`~/Library/Application Support/Claude/claude_desktop_config.json` on macOS.
([source](https://modelcontextprotocol.io/docs/develop/connect-local-servers))

No time limit is documented. Users have reported calls ending after about 4 minutes, which we have not checked. Claude
Code is the safer choice for long commands.

## Codex

```sh
codex mcp add smart-run -- smart-run mcp
```

Then raise the limit in `~/.codex/config.toml`, because Codex stops waiting after **60 seconds** by default
([example](../examples/codex.config.toml), [source](https://learn.chatgpt.com/docs/extend/mcp.md?surface=cli)).

## Antigravity

Add [this](../examples/antigravity.mcp_config.json) to `~/.gemini/config/mcp_config.json`. Without `timeoutSeconds`, calls
end after 180 seconds. ([source](https://antigravity.google/docs/mcp))

These settings were checked against each agent's documentation in January 2027. Our tests use the official MCP client
library, not the agents themselves.

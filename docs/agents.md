# Connect your agent

Every agent can use the `runspare` command as it is. The MCP server gives the same thing as tools:

- `get_hosts_status`: load and score of each machine
- `run_on_best_host`: choose, run, and return output and exit code
- `run_on_host`: the same on a machine you name

In either case, copy [the routing rule](../examples/CLAUDE.md) into your `CLAUDE.md` or `AGENTS.md`, so the agent knows
which commands to send.

**Time limits matter.** A tool call lasts as long as the command. If the agent gives up first, the command may be
stopped or keep running, depending on the agent. While it runs, asking for the same command again is refused. The
examples allow one hour; `run_on_best_host` itself stops after 600 seconds unless `timeout` says otherwise.

**When all machines are busy,** the command waits up to 10 minutes (`max_wait_minutes` in `hosts.json`) before it starts, and
that counts towards the agent's own time limit. The `runspare` command prints why it waits and its place in line. The tools
send the same as progress, which an app may show only to you, and report `waited_seconds` at the end. The agent should not
send the command again: it keeps its place and starts by itself. Claude Code moves calls of over 2 minutes to the
background, so it can go on with other work and gets the result later
([source](https://code.claude.com/docs/en/mcp)).

If an app cannot find `runspare`, use its full path, which `which runspare` or `where runspare` prints.

## Claude Code

The easiest way is [the plugin](../README.md#start). It needs `uv`, already allows one hour per call, and tells Claude
which commands to send, so you can skip the routing rule. Update it with `claude plugin update runspare@runspare`.

Without the plugin, for all your projects:

```sh
claude mcp add --transport stdio --scope user runspare -- runspare mcp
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
codex mcp add runspare -- runspare mcp
```

Then raise the limit in `~/.codex/config.toml`, because Codex stops waiting after **60 seconds** by default
([example](../examples/codex.config.toml), [source](https://learn.chatgpt.com/docs/extend/mcp.md?surface=cli)).

## Gemini CLI

```sh
gemini extensions install https://github.com/nmarandi/runspare
```

This needs `uv` and allows one hour per call. Or connect an installed `runspare` yourself; `--timeout` is in milliseconds:

```sh
gemini mcp add --scope user --timeout 3600000 runspare runspare mcp
```

Gemini CLI does not pass `SSH_AUTH_SOCK` on, so a key that only your SSH agent holds does not work there.
([source](https://github.com/google-gemini/gemini-cli/blob/main/docs/tools/mcp-server.md))

## GitHub Copilot CLI

```sh
copilot mcp add --timeout 3600000 runspare -- runspare mcp
```

`--timeout` is in milliseconds. Copilot's documentation describes a limit for long calls, but 12-minute calls also finished
without this setting (Copilot CLI 1.0.129). The plugin in `plugins/copilot` cannot set one.
([source](https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-mcp-servers))

## VS Code

```sh
code --add-mcp '{"name":"runspare","type":"stdio","command":"runspare","args":["mcp"]}'
```

That is for bash and zsh. In Windows PowerShell 5, write each inner `"` as `\"`.
([source](https://code.visualstudio.com/docs/agents/reference/mcp-configuration))

## Cursor

Add [this](../examples/claude_desktop_config.json) to `~/.cursor/mcp.json`. ([source](https://cursor.com/docs/mcp))

## Antigravity

Add [this](../examples/antigravity.mcp_config.json) to `~/.gemini/config/mcp_config.json`. Without `timeoutSeconds`, calls
end after 180 seconds. ([source](https://antigravity.google/docs/mcp))

## Any other agent

Most accept the same `mcpServers` block as [Claude Desktop](../examples/claude_desktop_config.json). The server speaks
MCP over stdio, and its command is `runspare mcp`. Agents without MCP can call the `runspare` command directly.

These settings were checked against each agent's documentation in January 2027. Our tests use the official MCP client
library, not the agents themselves. The Gemini extension and the Copilot plugin were also installed and started by hand.

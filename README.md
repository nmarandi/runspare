# runspare

[![runspare on Glama](https://glama.ai/mcp/servers/nmarandi/runspare/badges/score.svg)](https://glama.ai/mcp/servers/nmarandi/runspare)

Run heavy commands on whichever of your machines is freest. Made for AI coding agents such as Claude Code, Claude
Desktop, Codex and Antigravity, and just as usable by hand.

```text
$ runspare --pull dist -- npm run build
[runspare] local=0.42 desktop=0.18 -> REMOTE (desktop)
[runspare] sent 3 of 812 files
...
[runspare] pulled 14 files
```

Code makes the choice, so the agent spends no tokens reading `top`. Nothing of ours has to be installed on the other
machines: they only need SSH and Python 3.9 or newer.

![The live page of runspare stats: a busy laptop, a free desktop, and the next job going to the desktop](https://raw.githubusercontent.com/nmarandi/runspare/main/docs/live.png)

The [live page](#live-load-and-statistics) shows where the next job goes. The pictures here use made-up data.

## Start

You need SSH keys that already work for the other machines ([how](https://github.com/nmarandi/runspare/blob/main/docs/setup.md)).

**Claude Code**, with [uv](https://docs.astral.sh/uv/getting-started/installation/) installed. List your machines in a
terminal:

```sh
uvx runspare init
```

Then, inside Claude Code:

```text
/plugin marketplace add nmarandi/runspare
/plugin install runspare@runspare
```

**Any other agent, or by hand.** Install the command with one of these (`pipx` needs Python 3.11 or newer):

```sh
uv tool install runspare
pipx install runspare
```

Then list your machines and check them:

```sh
runspare init
runspare doctor
```

Last, connect your agent:

| Agent | Command |
|---|---|
| Codex | `codex mcp add runspare -- runspare mcp` |
| Gemini CLI | `gemini extensions install https://github.com/nmarandi/runspare` (needs uv) |
| GitHub Copilot CLI | `copilot mcp add --timeout 3600000 runspare -- runspare mcp` |
| VS Code | `code --add-mcp '{"name":"runspare","type":"stdio","command":"runspare","args":["mcp"]}'` |
| Claude Desktop, Cursor, Antigravity, others | [a few lines in a settings file](https://github.com/nmarandi/runspare/blob/main/docs/agents.md) |

[More on each agent](https://github.com/nmarandi/runspare/blob/main/docs/agents.md), including time limits, which matter for long commands.

## What happens on each run

1. **Measure.** All machines are asked at once, through [Glances 5](https://github.com/nicolargo/glances) if you run
   it, otherwise through a small probe over SSH.
2. **Choose.** The score is `0.6 * CPU + 0.4 * memory in use`; lower is freer. Another machine must win by 0.08, so
   near ties stay here. Only machines with the needed GPU memory, tags and shell count. If all of them are busy, the
   command [waits in line](#when-all-machines-are-busy).
3. **Copy.** Only changed files are sent. In git projects, files git ignores stay here.
4. **Run.** Output appears live and the exit code is the command's own.
5. **Bring back** the files you asked for with `--pull`. A local file that gets replaced is saved first in
   `~/.runspare/backups`, and one you edited meanwhile is left alone.

If the other machine is off or fails before the command starts, the next best one is used. Once a command has started,
it is never started again on its own.

## Commands

| | |
|---|---|
| `runspare [options] [--] COMMAND ARGS...` | run on the best machine |
| `runspare [options] -c "a && b"` | the same with shell syntax |
| `runspare init` | set up machines, or add more |
| `runspare doctor` | check everything and print fixes |
| `runspare status` | show load and scores |
| `runspare stats` | watch the live load, and see how long tasks took on each machine |
| `runspare trust` | approve this project's setup step |
| `runspare mcp` | start the MCP server |

Options: `--host NAME`, `--gpu`, `--needs TAG`, `--pull PATH`, `--sync MODE`, `--shell NAME`, `--timeout SECONDS`,
`--env NAME[=VALUE]`, `--log FILE`, `--dry-run`. Exit code 124 means the timeout stopped it, 125 that `runspare` itself
failed.

## Settings

Your machines are in `~/.runspare/hosts.json` ([example](https://github.com/nmarandi/runspare/blob/main/examples/hosts.example.json)). A project can have its own
`.runspare.json` ([example](https://github.com/nmarandi/runspare/blob/main/examples/project.runspare.json)).

Folders like `node_modules` are not copied, because they often hold files for one system. Name the install command in
the project file, and it runs on the other machine the first time and whenever its inputs change:

```json
{"setup": "npm ci", "setup_inputs": ["package-lock.json"]}
```

Approve it once with `runspare trust`. Until then the project only runs locally.

| Sync mode | Use it when |
|---|---|
| `auto` | normally: `rsync` if both machines have it and neither is native Windows, otherwise `builtin` |
| `git` | everything is committed, and the build reads git history |
| `syncthing` | [Syncthing](https://github.com/nmarandi/runspare/blob/main/docs/setup.md#syncthing) already keeps the project on both machines |
| `none` | the command needs no project files |

## When all machines are busy

A machine with over 90% processor use or over 85% memory in use gets no new command. If that is true for every machine
that could take it, the command waits, says why and its place in line, and starts by itself once a machine is free.
First come, first served, over all terminals and agents on this computer. After 10 minutes it starts anyway on the freest
machine. Commands started together also go one by one: the next one waits until the last one shows up in the load.

Change this in `hosts.json` with `"busy_cpu_percent"`, `"busy_memory_percent"` and `"max_wait_minutes"`; 0 minutes turns
waiting off. `--host NAME` never waits, and `--timeout` does not count the waiting.

## Live load and statistics

`runspare stats` opens one page that updates itself. At the top you see how busy every machine is right now, with moving
charts of processor, memory, graphics card and temperature, where the next job would go, and which commands wait in line. Below are the last 30 days: how long each
machine worked and when, which one is faster at each task, which Claude Code or Codex sessions started the runs, and the
latest runs. New runs appear within 10 seconds. A button switches between light and dark.

![Statistics of the last 30 days: when each machine worked, its share of the work, and the time used per day](https://raw.githubusercontent.com/nmarandi/runspare/main/docs/statistics.png)

The page works until you press Ctrl+C, and only on this computer. Meanwhile the other machines send a reading every 5
seconds over one SSH connection each; nothing keeps running there afterwards. `"live_seconds"` in `hosts.json` changes the
speed, from 1 to 60. Some machines report a temperature that is not real; the page says so next to it. Agents and scripts only get the short text
summary. The statistics count commands started through runspare on this computer, by you or by an agent.

The runs are saved in `~/.runspare/history.jsonl` on this computer only. **The command text is saved too**, so a password
typed into a command ends up there; values passed with `--env` do not. `"history_runs"` in `hosts.json` sets how many runs
are kept: 10000 unless you change it, and 0 saves none. Delete that file to forget old runs.

## Good to know

- **Your machines only.** Commands run with your full rights there. This is not a sandbox. `allow` and `deny` rules
  prevent accidents, not attacks.
- Your project is copied to the other machines, without files git ignores. Copies stay in `~/.runspare/workspaces`
  there; delete them whenever you like.
- Local environment variables are not copied. Use `--env`.
- A lost connection, or a laptop asleep for over 2 minutes, stops the command.
- On Linux and macOS, killing `runspare` itself with `kill -9` leaves a command it runs on this machine running.
- The score measures how busy a machine is, not how fast.
- Only commands started on this computer wait in one line. What other computers start there just counts as load.
- An edit that changes neither a file's size nor its modification time is not noticed.

## Tested

Automated tests run on Windows, Linux and macOS, including one over real SSH on Linux. Runs between two machines have
been tried for real from Windows to Windows only.

More: [setup](https://github.com/nmarandi/runspare/blob/main/docs/setup.md), [agents](https://github.com/nmarandi/runspare/blob/main/docs/agents.md), [other tools](https://github.com/nmarandi/runspare/blob/main/docs/appendix.md). MIT license.

<!-- mcp-name: io.github.nmarandi/runspare -->

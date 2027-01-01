# ai-agent-load-balancer

Run heavy commands on whichever of your machines is freest. Made for AI coding agents such as Claude Code, Claude
Desktop, Codex and Antigravity, and just as usable by hand.

```text
$ smart-run --pull dist -- npm run build
[smart-run] local=0.42 desktop=0.18 -> REMOTE (desktop)
[smart-run] sent 3 of 812 files
...
[smart-run] pulled 14 files
```

Code makes the choice, so the agent spends no tokens reading `top`. Nothing of ours has to be installed on the other
machines: they only need SSH and Python 3.9 or newer.

## Start

You need Python 3.11 or newer here, and SSH keys that already work for the other machines ([how](docs/setup.md)).

```sh
pipx install git+https://github.com/nmarandi/ai-agent-load-balancer
smart-run init
smart-run doctor
smart-run --dry-run hostname
```

Then [connect your agent](docs/agents.md).

## What happens on each run

1. **Measure.** All machines are asked at once, through [Glances 5](https://github.com/nicolargo/glances) if you run
   it, otherwise through a small probe over SSH.
2. **Choose.** The score is `0.6 * CPU + 0.4 * memory in use`; lower is freer. Another machine must win by 0.08, so
   near ties stay here. Only machines with the needed GPU memory, tags and shell count.
3. **Copy.** Only changed files are sent. In git projects, files git ignores stay here.
4. **Run.** Output appears live and the exit code is the command's own.
5. **Bring back** the files you asked for with `--pull`. A local file that gets replaced is saved first in
   `~/.smart-run/backups`, and one you edited meanwhile is left alone.

If the other machine is off or fails before the command starts, the next best one is used. Once a command has started,
it is never started again on its own.

## Commands

| | |
|---|---|
| `smart-run [options] [--] COMMAND ARGS...` | run on the best machine |
| `smart-run [options] -c "a && b"` | the same with shell syntax |
| `smart-run init` | set up machines, or add more |
| `smart-run doctor` | check everything and print fixes |
| `smart-run status` | show load and scores |
| `smart-run trust` | approve this project's setup step |
| `smart-run mcp` | start the MCP server |

Options: `--host NAME`, `--gpu`, `--needs TAG`, `--pull PATH`, `--sync MODE`, `--shell NAME`, `--timeout SECONDS`,
`--env NAME[=VALUE]`, `--log FILE`, `--dry-run`. Exit code 124 means the timeout stopped it, 125 that `smart-run` itself
failed.

## Settings

Your machines are in `~/.smart-run/hosts.json` ([example](examples/hosts.example.json)). A project can have its own
`.smart-run.json` ([example](examples/project.smart-run.json)).

Folders like `node_modules` are not copied, because they often hold files for one system. Name the install command in
the project file, and it runs on the other machine the first time and whenever its inputs change:

```json
{"setup": "npm ci", "setup_inputs": ["package-lock.json"]}
```

Approve it once with `smart-run trust`. Until then the project only runs locally.

| Sync mode | Use it when |
|---|---|
| `auto` | normally: `rsync` if both machines have it and neither is native Windows, otherwise `builtin` |
| `git` | everything is committed, and the build reads git history |
| `syncthing` | [Syncthing](docs/setup.md#syncthing) already keeps the project on both machines |
| `none` | the command needs no project files |

## Good to know

- **Your machines only.** Commands run with your full rights there. This is not a sandbox. `allow` and `deny` rules
  prevent accidents, not attacks.
- Your project is copied to the other machines, without files git ignores. Copies stay in `~/.smart-run/workspaces`
  there; delete them whenever you like.
- Local environment variables are not copied. Use `--env`.
- A lost connection, or a laptop asleep for over 2 minutes, stops the command.
- On Linux and macOS, killing `smart-run` itself with `kill -9` leaves a command it runs on this machine running.
- The score measures how busy a machine is, not how fast. Several commands started at the same instant may pick the
  same machine.
- An edit that changes neither a file's size nor its modification time is not noticed.

## Tested

Automated tests cover Windows and Linux. Runs between two machines have been tested for real from Windows to Windows
only. macOS, and real runs between other pairs, still need someone to try them.

More: [setup](docs/setup.md), [agents](docs/agents.md), [other tools](docs/appendix.md). MIT license.

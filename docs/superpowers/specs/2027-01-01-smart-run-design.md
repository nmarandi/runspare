# smart-run: design

Status: approved by the owner on 2027-01-01
Package: `ai-agent-load-balancer`. Command: `smart-run`.

"Owner" marks what the project owner decided or specified. "Proposed" marks a call made while writing this, open to correction.

## 1. Intent

People with several home computers run AI coding agents on one of them. Heavy commands (builds, full test suites, benchmarks, batch scripts, ML and OCR jobs) slow that machine down while the others sit idle. `smart-run` picks the freest machine in code, runs the command there, and returns the result. The agent spends no tokens reading monitor output.

It must work for anyone's mix of machines, not one person's setup (Owner).

### Goals

- Two or more hosts, any mix of Windows, macOS, Linux and WSL2, on a LAN or Tailscale.
- Any agent: Claude Code, Claude Desktop, Codex, Antigravity, or anything that can use MCP or a shell.
- The same inputs and metrics always give the same choice.
- Useful with only SSH and Python. Better with Glances.
- A new user gets from install to a first remote run with `init` and `doctor`.

### Non-goals

- Isolating untrusted commands or separating users. Hosts belong to one person who trusts them.
- Queues, job history, retries of a started command, or splitting one job over several hosts.
- Interactive commands or commands that need stdin.
- Implementing GNU Parallel, distcc, BuildKit, Ray or Nomad. They appear only in the docs appendix.

### Failures even if it technically works

- Local work is lost.
- A command runs twice because a connection dropped or an agent gave up waiting.
- The agent cannot tell a failed build from a failed dispatcher.
- Setup needs the user to edit source code.

## 2. Approaches considered

| Way to sync | Trade-off |
|---|---|
| **Built-in Python sync over SSH, with rsync when both ends have it (picked)** | Works on native Windows with no extra tools. We maintain the sync code. |
| rsync only | Proven, but Windows users must set up WSL and SSH inside it. |
| Syncthing only | No wait before each run, but always running, and a command can start before files arrive. |

The owner approved the picked way, with Syncthing, git and `none` as modes chosen per project.

## 3. What the user sees

```text
pipx install ai-agent-load-balancer
smart-run init
smart-run doctor
smart-run --pull dist/ -- npm run build
[smart-run] local=0.42 desktop=0.18 -> REMOTE (desktop)
```

### Commands

| Command | Does |
|---|---|
| `smart-run [options] [--] COMMAND ARGS...` | Runs on the best host |
| `smart-run [options] -c "SHELL STRING"` | Same, for pipes and `&&` |
| `smart-run init` | Creates `hosts.json`, or adds hosts to it |
| `smart-run doctor` | Checks every host and prints a fix for each problem |
| `smart-run status` | Prints metrics and scores |
| `smart-run trust` | Shows a project's setup command and approves it (section 10) |
| `smart-run mcp` | Starts the MCP server on stdio |

`init`, `doctor`, `status`, `trust` and `mcp` are reserved only as the first argument. Use `--` to run a program with one of those names.

Options: `--host ALIAS`, `--gpu`, `--needs TAG` (repeatable), `--pull PATH` (repeatable), `--sync MODE`, `--shell NAME`, `--timeout SECONDS`, `--env NAME[=VALUE]` (repeatable), `--log FILE`, `--dry-run`. Options end at the first word that is not an option, so `smart-run --dry-run hostname` works.

The CLI streams output live. Its own messages go to stderr with the prefix `[smart-run]`, so stdout contains only the command's output.

### Exit codes

The command's own exit code is passed through. The dispatcher uses 124 for a timeout and 125 for its own failures (bad config, no eligible host, lost connection). Because a command may also return those, MCP results have a separate `status` field and the CLI always prints a line on stderr for its own failures.

## 4. Structure

```text
src/smart_run/
  config.py      load and validate hosts.json and .smart-run.json
  metrics.py     Glances client, probe launch, parsing
  probe.py       stdlib-only metrics script, sent to hosts
  scoring.py     pure functions: metrics in, decision out
  files.py       project root, file list, excludes, path checks
  session.py     SSH session and frame protocol
  runner.py      stdlib-only program that runs on the remote host
  dispatch.py    metrics -> choice -> sync -> run -> pull
  cli.py         argument parsing and output
  setup_cmds.py  init and doctor
  mcp_server.py  three MCP tools over dispatch.py
tests/
scripts/         Glances service setup for each OS
examples/        hosts.example.json, .stignore, agent configs, CLAUDE.md rule
docs/            setup guides and appendix
pyproject.toml, README.md, LICENSE (MIT)
```

The only required dependency is the official `mcp` SDK. Everything else uses the standard library. Config is JSON because the standard library reads it.

Python: 3.11 or newer on the launching machine, 3.9 or newer on other hosts. `runner.py` and `probe.py` are sent over SSH on each run, so nothing of ours is installed on other hosts.

## 5. Configuration

User config is `~/.smart-run/hosts.json`, or the path in `SMART_RUN_CONFIG`.

```json
{
  "version": 1,
  "margin": 0.08,
  "weights": {"cpu": 0.6, "mem": 0.4},
  "min_free_vram_mb": 2048,
  "allow": [],
  "deny": [],
  "hosts": [
    {"alias": "local", "local": true, "os": "macos", "shells": {"bash": "/bin/bash"},
     "glances": {"url": "http://127.0.0.1:61208"}},
    {"alias": "desktop", "ssh": "me@192.168.1.20", "os": "windows",
     "python": "python",
     "shells": {"bash": "C:\\Program Files\\Git\\bin\\bash.exe"},
     "workspace_root": "~/.smart-run/workspaces",
     "tags": ["docker"],
     "path_prepend": [],
     "sync": "auto",
     "synced_roots": {"/Users/me/code": "D:\\code"},
     "glances": {"url": "http://192.168.1.20:61208", "username": "glances",
                 "password_file": "~/.smart-run/desktop.pass"}}
  ]
}
```

- Exactly one host is local. `ssh` may be `user@address` or an alias from `~/.ssh/config`.
- Only `alias`, `os`, and `ssh` or `local` are required. Unknown keys are errors, so typing mistakes show up.
- `path_prepend` holds folders put in front of PATH. On macOS and Linux, `init` fills it by asking the user's own interactive login shell for its PATH, so tools from Homebrew or nvm are found. Commands then run in a plain non-login shell, which starts faster. Edit this list after moving tools.
- Each host also gets its OS name as a tag, so `--needs linux` works.

A project may have `.smart-run.json` at its root, with `sync`, `exclude`, `include`, `pull`, `needs`, `shell`, `setup` and `setup_inputs`. It is repository content and may come from a stranger, so `setup` needs approval (section 10), and the file can never define hosts, environment values, paths on other hosts, or allow and deny rules. Call options override it, and it overrides host defaults.

## 6. Metrics

All hosts are checked at the same time. Each host tries Glances, then the probe.

**Glances 5.x.** `GET /api/5/cpu`, `/load` and `/mem`, and `/gpu` for GPU requests and status. Confirmed in the 5.0.1 docs and source, not yet on a running server:

- `load`: `min1`, `cpucore`
- `cpu`: `total` (percent)
- `mem`: `available`, `total` (bytes)
- `gpu`: `name`, `proc`, `mem`, where `mem` is a percentage

The whole Glances step has a 2 second limit per host. Proxies and redirects are off and replies are capped at 1 MB. Missing optional fields become "unknown"; missing required fields make Glances unusable for that host, and the probe runs. With a password, the client may use Basic auth or a token; measure which is faster, because Glances hashes passwords slowly by design.

**Probe.** `probe.py` runs over SSH, or in-process for the local host:

- Linux and WSL2: `/proc/loadavg`, CPU count, `/proc/meminfo`
- macOS: `os.getloadavg`, `sysctl`, `vm_stat`
- Windows: `GetSystemTimes` sampled twice, and `GlobalMemoryStatusEx`, through `ctypes`
- NVIDIA: `nvidia-smi`. AMD on Linux: the VRAM files in `/sys/class/drm`

SSH connection timeout is 2 seconds, and the whole probe is limited to 6.

GPU requests always run the probe too, because Glances does not report free VRAM in megabytes.

## 7. Choosing a host

Lower is freer.

```text
cpu   = clamp(load_1m / cores, 0, 1)      Linux, macOS, WSL2
      = clamp(cpu_percent / 100, 0, 1)    Windows, or when load is missing
mem   = clamp(1 - available / total, 0, 1)
base  = weights.cpu * cpu + weights.mem * mem
gpu   = 0.5 * used_vram_fraction + 0.5 * gpu_utilization
score = base, or 0.5 * base + 0.5 * gpu for GPU requests
```

Windows uses CPU percent because its load average is an emulation. Weights must be non-negative and sum to 1. A host with several GPUs is scored on the one with the most free VRAM; the command is not pinned to it.

Steps:

1. Drop hosts that are offline, lack a required tag or the requested shell, or for GPU requests have no GPU, too little free VRAM, or unreadable free VRAM. Keep a reason for each.
2. Take the remaining remote host with the lowest score. Equal scores go to the first in the config.
3. If local is eligible, go remote only when `remote < local - margin`.
4. If local is not eligible, use the best remote.
5. If local metrics cannot be read, stay local with a warning if local is otherwise eligible.
6. If nothing is eligible, fail with the reasons. Nothing runs.

If the chosen host fails before the command starts, remove it from the list and repeat these steps. The margin still applies, and a local machine that is not eligible is never used.

The decision line is always logged, for example `[smart-run] local=0.42 desktop=0.18 -> REMOTE (desktop)`.

**Known limit:** the score measures how busy a host is, not how fast. An idle small machine beats a half-busy large one. Commands launched at the same moment can also pick the same host, because metrics lag.

## 8. Remote session

One SSH connection handles the lock, sync, run and pull. Only `rsync` mode opens a second one, for the file transfer, while the first holds the lock.

```text
ssh -T -o BatchMode=yes -o ConnectTimeout=2 -o ServerAliveInterval=15
    -o ServerAliveCountMax=3 -o ForwardAgent=no -o ClearAllForwardings=yes
    -- TARGET  PYTHON -c "FIXED BOOTSTRAP"
```

The bootstrap is a constant string using only characters that are safe in `sh`, `cmd` and PowerShell. It reads `runner.py` from stdin and starts it. The command, paths and options follow as JSON on stdin, so user text never appears in a remote shell line.

After that both directions use frames: type, length, payload. Types cover the file list, wanted files, file data, started, stdout, stderr, exit, pull data and errors. This keeps the command's output apart from ours and shows whether the command started.

The runner:

1. Refuses to run as root on macOS and Linux. Windows administrator sessions are allowed, because Windows SSH logins for administrators are normally elevated; `doctor` warns about them.
2. Takes an operating system file lock on the workspace. If it is taken, it answers "busy".
3. Syncs, and runs the setup step if needed.
4. Checks that the command's first word can be found, when that word is a plain program name. If not, this counts as a failure before the start.
5. Starts the command with no stdin in its own process group.
6. Kills the whole process tree on timeout, when its stdin closes, or after 120 seconds without a heartbeat. The launching side sends one every 10 seconds. A laptop that sleeps longer than that loses the run, and the workspace is free again.
7. Sends the exit code, then the requested files.

### When something fails

| When | Automatic choice | `--host` / `run_on_host` |
|---|---|---|
| Before the command starts (SSH, sync, busy) | Choose again without that host (section 7), with a warning | Fail with the reason |
| After it starts | Report the connection as lost. **Never run it again.** | Same |
| The command itself fails | Return its exit code | Same |

The runner waits for a final "go" before starting. From the moment that is sent, the command counts as started.

**Duplicate runs.** The launching machine keeps a lock for each running project folder and command, covering local and remote runs. Asking for the same command again while it runs is refused with "already running". This stops an agent that gave up waiting from starting a second copy. A different command for a busy workspace goes to another host or runs locally.

### Environment variables

Local variables are not copied to other hosts, because they often hold secrets. `--env NAME` sends the current value and `--env NAME=VALUE` sets one; both also apply to local runs. Values are hidden in logs and dry runs. Writing `NODE_ENV=production npm run build` inside `-c` works too.

## 9. Shells and quoting

- Supported shells are `bash`, `sh`, `zsh` and `powershell`. The default is `bash`, which on Windows means Git Bash. `cmd` is not supported because it cannot be quoted safely.
- `init` stores full shell paths. On Windows this avoids `System32\bash.exe`, which opens WSL.
- A shell string (`-c`, or `command` in MCP) is passed unchanged as one argument to POSIX shells. For PowerShell, a fixed ending is added so the program's real exit code comes back instead of 1.
- Separate words are joined with `shlex.join` for POSIX shells. For PowerShell each word is single-quoted, and words containing `"` are rejected with advice to use `-c`, because PowerShell 5.1 passes them on wrongly.
- Local runs use the same shells and quoting as remote runs, always with `shell=False`.

## 10. Sync

**Project root:** the nearest folder at or above the current one that has `.smart-run.json` or `.git`, otherwise the current folder. The command runs in the matching subfolder. Syncing a home folder or a drive root is refused.

**Workspace:** `<workspace_root>/<project name>-<12 hex characters>`. The hash covers a random ID for the launching machine and the full project path, so two projects or two launching machines never share one.

**Files in a git project,** including one folder of a larger repository: tracked files, plus new files that `.gitignore` does not exclude. Local build output such as `dist/` or `target/` is normally ignored, so it does not overwrite the other machine's.

**Files elsewhere:** everything except the default excludes.

Default excludes are `.git`, `node_modules`, `build`, `.venv` and `__pycache__`. They do not apply to files git tracks, so a real source folder named `build` is sent. `exclude` adds patterns for all files. `include` sends files that would be skipped, such as an ignored `.env`. Ignored `.env` files are not sent by default, and a warning names them. Above 2 GB to send, sync stops and asks for excludes or another mode.

**Executable files:** taken from file permissions on macOS and Linux. On Windows they come from git, or from a `#!` first line for files git does not track, so `./gradlew` works on a Linux host.

### Sync modes

| Mode | How |
|---|---|
| `builtin` | Local sends the file list (path, size, time, mode). The runner compares it with its disk and asks for what differs. Files arrive in frames on the same connection. |
| `rsync` | Same file list, sent with `rsync --files-from`, while the session holds the lock. |
| `syncthing` | No transfer. `synced_roots` gives the remote path. Always warns that the last edits may not have arrived. |
| `git` | Requires a clean tree, including untracked files. Sends missing commits as a git bundle and checks out that exact commit in a separate workspace. Refuses submodules and LFS. Never changes the local repository. |
| `none` | No transfer. Uses `synced_roots` if it matches, otherwise a separate workspace without project files. |

`auto` uses the project's mode, then the host's, then rsync if neither end is native Windows and both have it, then `builtin`.

**Deleting:** the runner removes a remote file only if an earlier sync put it there and it is now gone locally. Build output stays, so later builds are incremental. `rsync --delete` is never used.

**Known limits:** an edit that keeps the same size and modification time is missed. Remote workspaces are not cleaned up automatically; the docs say where they are.

### Setup step

Owner's choice, over having the agent include the install command or keeping it in `hosts.json`.

Dependencies such as `node_modules` are not copied, because they often contain files for one OS. A project can say how to install them:

```json
{"setup": "npm ci", "setup_inputs": ["package-lock.json"]}
```

- It runs on the remote host after sync, the first time and whenever the command or an input file changes. It counts towards the timeout. It never runs locally.
- It must be approved once per project with `smart-run trust`, which asks at a terminal, and again if the command changes. Until then only the local machine is eligible, and a warning says why.
- If it fails, the command has not started, so the normal rules for choosing again apply.
- It is skipped in `syncthing` and `none` modes, where the remote folder is not ours.

### Pulling results back

- Paths must be relative, inside the project, and not the project root or `.git`.
- Files are pulled after success and after an ordinary failure, since test reports matter then. They are not pulled after a timeout.
- Only new or different files are written, each through a temporary file and a rename. Nothing local is deleted.
- Before replacing a file, the old version is copied to `~/.smart-run/backups/<run>`, unless it is exactly what the last pull wrote. The newest 20 runs are kept.
- A local file changed since the run began is not overwritten. It is reported as a warning.
- A missing path is a warning.
- When the command ran locally, pull does nothing.

### Path checks, both directions

Reject absolute paths, `..`, drive letters, `:` on Windows, reserved Windows names, and anything that passes through a symlink out of the root. Report names that differ only by case when the target ignores case. Symlinks inside the project are kept on macOS and Linux, and skipped with a warning on Windows.

## 11. Security

- Aliases must match `[A-Za-z0-9_-]+` and exist in the config. No call can supply an SSH address.
- SSH targets are checked when the config loads: no leading `-`, no spaces, no `root@`.
- SSH host keys are never accepted automatically. `doctor` tells the user to connect once by hand.
- `allow` and `deny` are regular expressions matched against the command, for local and remote runs. Deny wins. The docs say this prevents accidents and is not a security boundary.
- Passwords are read from files. `doctor` warns when other users can read one. They never appear in logs, dry runs or errors.
- Glances listens on `127.0.0.1` on a machine that only launches, and on one LAN or Tailscale address elsewhere, never `0.0.0.0`. The guides add a firewall rule for the launching machine only and a password. Basic auth over HTTP can be read on the LAN, and the docs say so.
- `init`, `doctor` and the scripts never generate SSH keys, change SSH config or open a firewall silently. They print those commands for the user.

## 12. MCP server

Runs on stdio and uses the same dispatcher.

- `get_hosts_status()`: for each host: online, source (`glances`, `ssh_fallback` or `local_probe`), metrics, score, GPUs, tags, error.
- `run_on_best_host(command, cwd, require_gpu=false, pull_paths=[], sync_mode="auto", timeout=600, dry_run=false, needs=[], shell=null, env={})`
- `run_on_host(host, command, cwd, ...)`: the same options. Tags and VRAM limits become warnings, because the caller chose the host.

`cwd` must be an existing absolute folder. Results contain `status` (`ok`, `command_failed`, `timeout`, `connection_lost`, `dispatcher_error`, `dry_run`), `host`, `scores`, `reasons`, `exit_code`, `stdout`, `stderr`, `duration_seconds`, `pulled_files`, `warnings` and `log_file`.

Each output stream is capped at 20,000 characters: the first 5,000 and the last 15,000, with a note of how much was cut. Full output goes to `~/.smart-run/logs`, readable only by the user, keeping the newest 50.

The server sends progress every 10 seconds. Agents have their own tool time limits, so each example config shows how to raise it. If the agent cancels the call or closes the server, the run is killed. If it stops waiting without cancelling, the run finishes, its log is kept, and the duplicate check above prevents a second copy. There is no start-now, check-later tool.

## 13. Dry run

Reads live metrics and prints metrics, scores, exclusions, the chosen host, sync mode, file count and size, the exact SSH arguments and the JSON request. It does not lock, send files or run anything.

## 14. init and doctor

`init` detects the local machine, then asks for each host's SSH address and alias. Over SSH it finds the OS, Python, shells, cores, GPU, rsync and Glances, shows the entry, and saves after a yes. An existing file is backed up and added to, never replaced.

`doctor` checks, per host: SSH and host key, Python version, that all 256 byte values survive a round trip, shells, a writable workspace, clock difference over 2 seconds (it confuses build tools), Glances, rsync, and GPU readings. Each failure prints one exact fix.

## 15. Setup material

- SSH keys and `~/.ssh/config` for each OS, including Windows OpenSSH Server and its separate key file for administrators. Tailscale note.
- Glances 5.x as a background service: systemd user unit, launchd agent, Windows scheduled task. Each has an uninstall step and restarts if the address is not ready at boot.
- WSL2: how to reach it from the LAN, and why native Windows is simpler.
- `--enable-mcp` in Glances as an optional diagnostic only.
- Syncthing guide and `.stignore` matching the default excludes.
- Agent setup for Claude Code (`claude mcp add` and `.mcp.json`), Claude Desktop, Codex and Antigravity. Check each format against current docs when writing it.
- A short `CLAUDE.md` / `AGENTS.md` rule: send builds, full test suites, benchmarks and batch jobs through `smart-run`; keep quick, interactive, git and editing commands local.
- Appendix: when to use GNU Parallel, distcc with ccache, Icecream, BuildKit, Ray or Nomad, and how this compares with the SSH MCP projects the owner listed. Check their versions and the CVE claim against sources before publishing.

## 16. Testing

Unit tests, on Windows, macOS and Linux in CI:

- Glances replies: normal, missing fields, wrong types, slow, unauthorized, unreachable
- Scoring, clamping, margin edges, ties, GPU filtering, tags, offline hosts
- Quoting and injection: quotes, `;`, `$()`, backticks, `&`, `%VAR%`, newlines, Unicode
- Hostile config, project files, paths and file entries
- Sync: add, change, delete, kept build output, same name with different case
- Pull conflicts, output cap, exit codes, dry run with no side effects
- Connection lost before and after start, missed heartbeats, and a repeated request, proving the command never runs twice
- Setup approval, when setup runs again, missing programs, and backups made by pull

The runner is also tested as a local subprocess, which covers the protocol without SSH. On Linux, CI runs the full path over SSH to itself.

Smoke tests by hand, with exact commands in the docs: `smart-run --dry-run hostname`, a forced offline fallback, a `--pull` round trip, and one MCP call. These run for real between two Windows PCs before release. The README states which OS pairs have been tested for real.

## 17. Left to the builder

Frame layout, function names, log file names, exact message wording, and the order of work, as long as each step can be tested on its own.

Publishing to GitHub or PyPI, installing services, and changing a firewall each need the owner's separate yes.

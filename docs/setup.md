# Setup

"Launcher" is the machine your agent runs on. "Host" is any other machine.

## SSH keys

1. On the launcher, make a key if you have none:

   ```sh
   ssh-keygen -t ed25519
   ```

2. Turn on the SSH server on each host.
   - **Linux and WSL2:** `sudo apt install openssh-server`
   - **macOS:** System Settings > General > Sharing > Remote Login
   - **Windows**, in an administrator PowerShell:

     ```powershell
     Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
     Set-Service sshd -StartupType Automatic
     Start-Service sshd
     ```

3. Put the launcher's public key (`~/.ssh/id_ed25519.pub`) on the host.
   - **Linux and macOS:** `ssh-copy-id me@192.168.1.20`
   - **Windows, normal account:** add the line to `C:\Users\me\.ssh\authorized_keys`.
   - **Windows, administrator account:** add it to `C:\ProgramData\ssh\administrators_authorized_keys` instead, then
     limit who can change that file:

     ```powershell
     icacls C:\ProgramData\ssh\administrators_authorized_keys /inheritance:r /grant "Administrators:F" /grant "SYSTEM:F"
     ```

     Commands then run with administrator rights. A normal account is safer.

4. Connect once by hand, compare the key it shows with the host, and accept it:

   ```sh
   ssh me@192.168.1.20
   ```

`smart-run` never accepts a new host key by itself and never asks for a password.

A short name in `~/.ssh/config` is handy, and `hosts.json` can use it:

```text
Host desktop
    HostName 192.168.1.20
    User me
    IdentityFile ~/.ssh/id_ed25519
```

Give hosts a fixed address in your router, so the name keeps working.

**Tailscale:** use the host's Tailscale address or name in the same places. Nothing else changes.

**WSL2:** it sits behind Windows' own network, so other machines cannot reach it directly. Using Windows itself as the
host is simpler. If you need Linux, turn on mirrored networking (`networkingMode=mirrored` under `[wsl2]` in
`%UserProfile%\.wslconfig`), run the SSH server in WSL on another port such as 2222, and allow that port in the
Hyper-V firewall.

## Glances (optional, faster)

Without Glances, each check opens an SSH connection, which takes about a second. Glances answers over HTTP instead.

On every machine, including the launcher:

```sh
pipx install "glances[web]>=5,<6"
```

Then install the service with the machine's **own** address. The launcher only needs `127.0.0.1`.

| System | Command |
|---|---|
| Linux | `scripts/glances-linux.sh install 192.168.1.20` |
| macOS | `scripts/glances-macos.sh install 192.168.1.20` |
| Windows, administrator PowerShell | `.\scripts\glances-windows.ps1 install 192.168.1.20` |

The scripts refuse to listen on all addresses, ask for a password unless the address is `127.0.0.1`, and print a
firewall command that lets in only the launcher. Run that command yourself. `uninstall` removes the service.

On the launcher, save the password in a file only you can read, and add Glances to that host in `hosts.json`:

```json
"glances": {"url": "http://192.168.1.20:61208", "password_file": "~/.smart-run/desktop.pass"}
```

The password crosses your network unencrypted, so do not reuse one. Tailscale encrypts it.

Check it with `smart-run doctor`.

**Glances' own MCP server** (`--enable-mcp`, at `/mcp` and `/mcp/sse`) is only useful for asking an agent to look into a
machine's load by hand. `smart-run` does not use it, and every question to it costs tokens.

## Syncthing

For projects you work on all the time, [Syncthing](https://syncthing.net) can keep a copy on each host, so nothing is
sent when a command starts.

1. Share the project's parent folder between the machines in Syncthing.
2. Save [examples/stignore](../examples/stignore) as `.stignore` in it, on every machine.
3. Tell `smart-run` where the copy is, in that host's entry:

   ```json
   "sync": "syncthing", "synced_roots": {"/Users/me/code": "D:\\code"}
   ```

A command can start before Syncthing has delivered your last edit, so `smart-run` warns each time. Files the command
creates are synced back by Syncthing. The setup step is skipped in this mode.

## Check it

```sh
smart-run doctor
smart-run --dry-run hostname
smart-run --host desktop hostname
```

**Offline fallback.** Nothing needs unplugging. This config has one host that cannot exist:

```sh
echo '{"version":1,"hosts":[{"alias":"local","local":true,"os":"linux","shells":{"bash":"bash"}},{"alias":"gone","ssh":"nobody@192.0.2.1","os":"linux"}]}' > /tmp/offline.json
SMART_RUN_CONFIG=/tmp/offline.json smart-run hostname
```

It should print `gone=n/a -> LOCAL` and this machine's name. On Windows, run it in Git Bash and use your `local` entry
from `hosts.json`.

**Bringing files back:**

```sh
smart-run --host desktop --pull made.txt -c "echo hello > made.txt"
cat made.txt
```

**MCP:** ask your agent to "call get_hosts_status", or run:

```sh
npx @modelcontextprotocol/inspector smart-run mcp
```

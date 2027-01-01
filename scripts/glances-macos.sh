#!/bin/sh
# Run Glances 5 as a launchd agent for smart-run. It starts when you log in.
#   scripts/glances-macos.sh install ADDRESS [PORT]
#   scripts/glances-macos.sh uninstall
# ADDRESS is this machine's own LAN or Tailscale address, or 127.0.0.1 on a machine that only launches commands.
set -eu
label=smart-run.glances
plist="$HOME/Library/LaunchAgents/$label.plist"
conf="$HOME/.config/smart-run/glances.conf"

case "${1:-}" in
uninstall)
    launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
    rm -f "$plist" "$conf"
    echo "Removed. Glances itself is still installed."
    exit 0 ;;
install) ;;
*) sed -n '2,5p' "$0"; exit 2 ;;
esac

address="${2:-}" port="${3:-61208}"
case "$address" in
"" | 0.0.0.0 | :: | "*") echo "Give one LAN or Tailscale address, never all of them." >&2; exit 2 ;;
*[!0-9A-Fa-f.:]*) echo "ADDRESS must be an IP address." >&2; exit 2 ;;
esac
case "$port" in *[!0-9]*) echo "PORT must be a number." >&2; exit 2 ;; esac
glances=$(command -v glances) || { echo "Install it first: pipx install 'glances[web]>=5,<6'" >&2; exit 1; }
case "$("$glances" --version)" in *" 5."* | *v5.* | 5.*) ;; *) echo "This needs Glances 5." >&2; exit 1 ;; esac

mkdir -p "$(dirname "$plist")" "$(dirname "$conf")"
umask 077
{
    printf '[outputs]\nbind_address=%s\nport=%s\n' "$address" "$port"
    if [ "$address" != 127.0.0.1 ]; then
        echo "Choose a password for Glances." >&2
        printf 'password=%s\n' "$("$glances" --set-password | tail -n 1)"
    fi
} > "$conf"
grep -q '^password=pbkdf2_' "$conf" || [ "$address" = 127.0.0.1 ] || { rm -f "$conf"; echo "No password was set." >&2; exit 1; }

cat > "$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array>
    <string>$glances</string><string>-s</string><string>--disable-webui</string><string>-C</string><string>$conf</string>
  </array>
  <key>RunAtLoad</key><true/>
  <!-- The address may not exist yet right after login, so keep trying. -->
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
</dict></plist>
PLIST
launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$plist"

echo "Running on $address:$port."
if [ "$address" != 127.0.0.1 ]; then
    echo "macOS may ask whether Python can accept connections; allow it. The built-in firewall cannot limit"
    echo "this to one address, so the password is what protects it."
fi

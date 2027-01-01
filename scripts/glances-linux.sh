#!/bin/sh
# Run Glances 5 as a systemd user service for smart-run.
#   scripts/glances-linux.sh install ADDRESS [PORT]
#   scripts/glances-linux.sh uninstall
# ADDRESS is this machine's own LAN or Tailscale address, or 127.0.0.1 on a machine that only launches commands.
set -eu
unit="$HOME/.config/systemd/user/smart-run-glances.service"
conf="$HOME/.config/smart-run/glances.conf"

case "${1:-}" in
uninstall)
    systemctl --user disable --now smart-run-glances.service || true
    rm -f "$unit" "$conf"
    systemctl --user daemon-reload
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

mkdir -p "$(dirname "$unit")" "$(dirname "$conf")"
umask 077
{
    printf '[outputs]\nbind_address=%s\nport=%s\n' "$address" "$port"
    if [ "$address" != 127.0.0.1 ]; then
        echo "Choose a password for Glances." >&2
        printf 'password=%s\n' "$("$glances" --set-password | tail -n 1)"
    fi
} > "$conf"
grep -q '^password=pbkdf2_' "$conf" || [ "$address" = 127.0.0.1 ] || { rm -f "$conf"; echo "No password was set." >&2; exit 1; }

cat > "$unit" <<UNIT
[Unit]
Description=Glances for smart-run

[Service]
ExecStart="$glances" -s --disable-webui -C "$conf"
# The address may not exist yet right after boot.
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable smart-run-glances.service
systemctl --user restart smart-run-glances.service

echo "Running on $address:$port. To start it at boot without logging in:"
echo "  sudo loginctl enable-linger $(id -un)"
if [ "$address" != 127.0.0.1 ]; then
    echo "If this machine has a firewall, allow only the launching machine (replace LAUNCHER_IP):"
    echo "  sudo ufw allow from LAUNCHER_IP to $address port $port proto tcp"
fi

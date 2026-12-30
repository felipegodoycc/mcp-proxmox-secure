#!/bin/bash
# Installs mcp-proxmox-secure as a systemd service on this machine (a Debian-based Proxmox node or LXC)
# and starts it once Telegram is configured. pve/install.sh runs it for you, on the node or inside the LXC.
#
#   install-server.sh <source dir> <config dir>
set -euo pipefail
src=$1 out=$2
config=$out/config.toml
say() { echo "==> $*"; }
[[ $EUID -eq 0 && -f $config ]] || { echo "usage (as root): $0 <source dir> <config dir with config.toml>" >&2; exit 2; }

id mcp-proxmox-secure &>/dev/null ||
	useradd --system --home-dir /var/lib/mcp-proxmox-secure --shell /usr/sbin/nologin mcp-proxmox-secure
pkgs=()
python3 -c 'import ensurepip' 2>/dev/null || pkgs+=(python3-venv)
command -v ssh >/dev/null || pkgs+=(openssh-client)
command -v curl >/dev/null || pkgs+=(curl)
if ((${#pkgs[@]})); then
	apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${pkgs[@]}" >/dev/null
fi
[[ -x /opt/mcp-proxmox-secure/bin/python ]] || python3 -m venv /opt/mcp-proxmox-secure
/opt/mcp-proxmox-secure/bin/pip install -q --upgrade "$src"

[[ $out == /etc/mcp-proxmox-secure ]] || sed -i "s|/etc/mcp-proxmox-secure|$out|g" "$config"
# root owns everything and the service group reads it; ssh wants private keys 0600 and owned by their user
chown -R root:mcp-proxmox-secure "$out"
find "$out" -type d -exec chmod 0750 {} +
find "$out" -type f -exec chmod 0640 {} +
for k in mcp-read mcp-ops mcp-node mcp-create; do
	if [[ -f $out/ssh/$k ]]; then chown mcp-proxmox-secure "$out/ssh/$k" && chmod 0600 "$out/ssh/$k"; fi
done

sed "s|/etc/mcp-proxmox-secure/config.toml|$config|" "$src/deploy/mcp-proxmox-secure.service" \
	>/etc/systemd/system/mcp-proxmox-secure.service
install -o root -g root -m 0755 "$src/deploy/mcp-proxmox-secure-update" /usr/local/sbin/mcp-proxmox-secure-update
install -o root -g root -m 0644 "$src/deploy/mcp-proxmox-secure-update.path" "$src/deploy/mcp-proxmox-secure-update.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now mcp-proxmox-secure-update.path
systemctl enable mcp-proxmox-secure >/dev/null 2>&1

if [[ ! -s $out/secrets/telegram-bot-token ]] || grep -q '^chat_id = 123456789\|^approver_ids = \[123456789\]' "$config"; then
	say "Telegram is not configured yet: edit [telegram] in $config and secrets/telegram-bot-token, then: systemctl restart mcp-proxmox-secure"
	exit 0
fi
systemctl restart mcp-proxmox-secure
sleep 3
if systemctl is-active --quiet mcp-proxmox-secure; then
	say "server running (port 8765; set tls_cert and tls_key in config.toml for HTTPS)"
else
	say "the server did not start: journalctl -u mcp-proxmox-secure -n 50"
fi

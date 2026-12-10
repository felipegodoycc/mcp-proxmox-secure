#!/bin/bash
# Prepares one guest (LXC or VM, Debian/Ubuntu) for mcp-proxmox-secure.
# Run as root on the guest, from a copy of this repository's guest/ folder:
#   ./install-guest.sh --from 192.0.2.10 --read-key 'ssh-ed25519 AAAA... mcp-read' --ops-key 'ssh-ed25519 AAAA... mcp-ops'
# Omit --ops-key to give the guest read-only access.
set -euo pipefail
cd "$(dirname "$0")"

from='' read_key='' ops_key=''
while (($#)); do
	case $1 in
	--from) from=$2; shift 2 ;;
	--read-key) read_key=$2; shift 2 ;;
	--ops-key) ops_key=$2; shift 2 ;;
	*) echo "unknown option $1" >&2; exit 2 ;;
	esac
done
[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
[[ $from =~ ^[0-9a-fA-F.:/,]+$ ]] || { echo "--from must be the MCP server's IP (or CIDR)" >&2; exit 2; }
[[ $read_key == ssh-* ]] || { echo "--read-key must be an SSH public key" >&2; exit 2; }
[[ -z $ops_key || $ops_key == ssh-* ]] || { echo "--ops-key must be an SSH public key" >&2; exit 2; }

missing=()
command -v sudo >/dev/null || missing+=(sudo)
command -v sshd >/dev/null || [[ -x /usr/sbin/sshd ]] || missing+=(openssh-server)
if ((${#missing[@]})); then
	apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${missing[@]}" >/dev/null
fi
systemctl enable --now ssh >/dev/null 2>&1 || true

install -o root -g root -m 0755 mcp-guest-read /usr/local/sbin/mcp-guest-read
install -o root -g root -m 0755 mcp-guest-ops /usr/local/sbin/mcp-guest-ops
install -d -o root -g root -m 0755 /etc/mcp-guest
[[ -f /etc/mcp-guest/logs.allow ]] || install -o root -g root -m 0644 /dev/null /etc/mcp-guest/logs.allow

add_user() { # add_user <name> <dispatcher> <public key>
	id "$1" &>/dev/null || useradd --system --create-home --home-dir "/var/lib/$1" --shell /bin/bash "$1"
	passwd -l "$1" >/dev/null
	install -d -o "$1" -g "$1" -m 0700 "/var/lib/$1/.ssh"
	# shellcheck disable=SC2016 # $SSH_ORIGINAL_COMMAND must be written literally, for sshd to expand
	printf 'command="sudo -n %s \\"$SSH_ORIGINAL_COMMAND\\"",restrict,from="%s" %s\n' "$2" "$from" "$3" \
		>"/var/lib/$1/.ssh/authorized_keys"
	chown "$1:$1" "/var/lib/$1/.ssh/authorized_keys"
	chmod 0600 "/var/lib/$1/.ssh/authorized_keys"
}

sudoers=$(mktemp)
add_user mcp-read /usr/local/sbin/mcp-guest-read "$read_key"
echo 'mcp-read ALL=(root) NOPASSWD: /usr/local/sbin/mcp-guest-read *' >>"$sudoers"
if [[ -n $ops_key ]]; then
	add_user mcp-ops /usr/local/sbin/mcp-guest-ops "$ops_key"
	echo 'mcp-ops ALL=(root) NOPASSWD: /usr/local/sbin/mcp-guest-ops *' >>"$sudoers"
elif [[ -f /var/lib/mcp-ops/.ssh/authorized_keys ]]; then
	: >/var/lib/mcp-ops/.ssh/authorized_keys # guest switched to read-only: revoke the ops key
fi
visudo -cqf "$sudoers"
install -o root -g root -m 0440 "$sudoers" /etc/sudoers.d/mcp-guest
rm -f "$sudoers"

echo "Done. Add log files the MCP may read, one absolute path per line, to /etc/mcp-guest/logs.allow"

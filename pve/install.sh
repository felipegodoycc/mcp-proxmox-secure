#!/bin/bash
# shellcheck disable=SC2016  # perl one-liners are single-quoted on purpose
# Interactive installer, run as root on any Proxmox VE node of the cluster.
#
# It creates the Proxmox user and tokens and the SSH identities, lists the cluster's
# guests so you can pick the ones to pair, installs the guest side in each of them
# (LXC through pct, VMs through the QEMU guest agent, on whichever node they run),
# writes the configuration and, by default, installs and starts the server on this node.
#
#   ./pve/install.sh                                     # server on this node, menus for the rest
#   ./pve/install.sh --server none --mcp-ip 192.0.2.70   # server elsewhere (Docker, local)
#
# Run it again to pair more guests: existing keys, tokens and settings are reused.
set -euo pipefail

repo=$(cd "$(dirname "$0")/.." && pwd)
out='' server=node mcp_ip='' guests_arg='' ops_arg='' assume_yes=0
tg_token_file='' tg_chat='' tg_approver=''

usage() {
	sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
	cat <<'EOF'
Options:
  --server node|none        install and start the server on this node (default), or only write the config
  --mcp-ip IP                address the server reaches guests from (default with --server node: this node)
  --guests LIST              comma-separated VMIDs to pair (default: ask)
  --ops-guests LIST          VMIDs that also get the approval-only root user (default: ask; "none" for none)
  --telegram-token-file F    file holding the Telegram bot token (default: ask)
  --telegram-chat-id ID      chat where approval requests are posted (default: ask)
  --telegram-approver ID     Telegram user id allowed to approve (default: ask)
  --out DIR                  configuration directory (default: /etc/mcp-proxmox-secure with --server node,
                             /root/mcp-proxmox-secure-config with --server none)
  --yes                      do not ask for confirmation
EOF
}
die() { echo "error: $*" >&2; exit 1; }
say() { echo "==> $*"; }

while (($#)); do
	case $1 in
	--server) server=$2; shift 2 ;;
	--mcp-ip) mcp_ip=$2; shift 2 ;;
	--telegram-token-file) tg_token_file=$2; shift 2 ;;
	--telegram-chat-id) tg_chat=$2; shift 2 ;;
	--telegram-approver) tg_approver=$2; shift 2 ;;
	--guests) guests_arg=$2; shift 2 ;;
	--ops-guests) ops_arg=$2; shift 2 ;;
	--out) out=$2; shift 2 ;;
	--yes) assume_yes=1; shift ;;
	-h | --help) usage; exit 0 ;;
	*) die "unknown option $1 (see --help)" ;;
	esac
done

[[ $EUID -eq 0 || -n ${MCP_INSTALL_TEST:-} ]] || die "run as root on a Proxmox VE node"
for c in pvesh pveum perl ssh-keygen base64 whiptail; do command -v "$c" >/dev/null || die "$c not found: is this a Proxmox VE node?"; done
[[ $server == node || $server == none ]] || die "--server must be node or none"
if [[ -z $out ]]; then
	if [[ $server == node ]]; then out=/etc/mcp-proxmox-secure; else out=/root/mcp-proxmox-secure-config; fi
fi

json() { perl -MJSON::PP -0777 -ne "$1"; } # json '<perl code using $d = decode_json($_)>'

# ---- cluster inventory ----
local_node=$(hostname)
declare -A node_ip
while read -r name ip; do node_ip[$name]=$ip; done < <(
	pvesh get /cluster/status --output-format json |
		json 'for (@{decode_json($_)}) { print "$_->{name} $_->{ip}\n" if $_->{type} eq "node" && $_->{ip} }'
)
declare -A g_name g_type g_node g_status
while read -r vmid type node status name; do
	g_type[$vmid]=$type g_node[$vmid]=$node g_status[$vmid]=$status g_name[$vmid]=$name
done < <(
	pvesh get /cluster/resources --type vm --output-format json |
		json 'for (sort { $a->{vmid} <=> $b->{vmid} } @{decode_json($_)}) {
			next if $_->{template};
			print join(" ", $_->{vmid}, $_->{type}, $_->{node}, $_->{status}, $_->{name} // "-"), "\n" }'
)
((${#g_type[@]})) || die "no guests found in the cluster"
[[ -n $mcp_ip || $server == none ]] || mcp_ip=${node_ip[$local_node]:-}
[[ $mcp_ip =~ ^[0-9a-fA-F.:]+$ ]] || die "--mcp-ip must be the IP address the MCP server reaches the guests from"

# Run a command on a node: locally, or over the cluster's root SSH.
on_node() {
	local node=$1; shift
	if [[ $node == "$local_node" ]]; then "$@"; else ssh -o BatchMode=yes "root@${node_ip[$node]:-$node}" -- "$(printf '%q ' "$@")"; fi
}

# Run a bash script inside a guest. Prints its output; returns its exit code.
in_guest() {
	local vmid=$1 script=$2
	case ${g_type[$vmid]} in
	lxc) on_node "${g_node[$vmid]}" pct exec "$vmid" -- bash -c "$script" ;;
	qemu)
		local res
		res=$(on_node "${g_node[$vmid]}" qm guest exec "$vmid" --timeout 600 -- bash -c "$script") || return 1
		printf '%s' "$res" | json '$d = decode_json($_); print $d->{"out-data"} // ""; print STDERR $d->{"err-data"} // ""; exit($d->{exitcode} // 1)'
		;;
	esac
}

# Write a local file inside a guest (base64 through in_guest, works for LXC and VMs alike).
put_file() {
	local vmid=$1 src=$2 dst=$3
	in_guest "$vmid" "echo '$(base64 -w0 "$src")' | base64 -d > '$dst' && chmod 0755 '$dst'"
}

# ---- choose guests ----
running=()
for vmid in $(printf '%s\n' "${!g_type[@]}" | sort -n); do
	[[ ${g_status[$vmid]} == running ]] && running+=("$vmid")
done

pick() { # pick <title> <default on|off> <vmids...> -> prints chosen VMIDs
	local title=$1 default=$2; shift 2
	local items=()
	for vmid in "$@"; do items+=("$vmid" "${g_name[$vmid]} (${g_type[$vmid]} on ${g_node[$vmid]})" "$default"); done
	whiptail --title "mcp-proxmox-secure" --separate-output --checklist "$title" 20 76 12 "${items[@]}" 3>&1 1>&2 2>&3
}

if [[ (-z $guests_arg || -z $ops_arg) && ! -t 0 ]]; then
	die "no terminal for the menu: pass the VMIDs with --guests and --ops-guests"
fi
if [[ -n $guests_arg ]]; then
	mapfile -t chosen < <(tr ',' '\n' <<<"$guests_arg")
else
	mapfile -t chosen < <(pick "Guests the MCP may read (only running guests are listed)" off "${running[@]}")
fi
((${#chosen[@]})) || die "no guests chosen"
for vmid in "${chosen[@]}"; do
	[[ -n ${g_type[$vmid]:-} ]] || die "guest $vmid does not exist"
	[[ ${g_status[$vmid]} == running ]] || die "guest $vmid is not running"
done

if [[ $ops_arg == none ]]; then
	ops=()
elif [[ -n $ops_arg ]]; then
	mapfile -t ops < <(tr ',' '\n' <<<"$ops_arg")
else
	mapfile -t ops < <(pick "Guests where approved changes may run (root, only after Telegram approval)" on "${chosen[@]}")
fi
is_ops() { local v; for v in "${ops[@]}"; do [[ $v == "$1" ]] && return 0; done; return 1; }

echo
echo "MCP server address: $mcp_ip"
echo "Configuration dir:  $out"
for vmid in "${chosen[@]}"; do
	printf '  %-6s %-24s %-5s on %-10s %s\n' "$vmid" "${g_name[$vmid]}" "${g_type[$vmid]}" "${g_node[$vmid]}" \
		"$(is_ops "$vmid" && echo "read + approved changes" || echo "read only")"
done
if ((!assume_yes)); then
	read -rp "Continue? [y/N] " answer
	[[ $answer == [yY]* ]] || exit 1
fi

# ---- node side: directory, SSH identities, Proxmox tokens, CA ----
install -d -m 0700 "$out" "$out/secrets" "$out/ssh"
for k in mcp-read mcp-ops; do
	[[ -f $out/ssh/$k ]] || ssh-keygen -q -t ed25519 -N '' -C "$k" -f "$out/ssh/$k"
done
if [[ ! -s $out/secrets/pve-read-token || ! -s $out/secrets/pve-ops-token ]]; then
	say "creating the Proxmox user, roles and API tokens"
	OUT_DIR=$out "$repo/pve/setup-pve-token.sh"
	[[ -s $out/secrets/pve-read-token && -s $out/secrets/pve-ops-token ]] ||
		die "the mcp@pve tokens already exist but their secrets are not in $out/secrets; remove them (pveum user token remove mcp@pve read|ops) and run again"
fi
cp "${PVE_ROOT_CA:-/etc/pve/pve-root-ca.pem}" "$out/pve-root-ca.pem"
touch "$out/ssh/known_hosts"

# ---- guest side ----
guest_script=$(
	cat <<'EOF'
set -e
. /etc/os-release
case " $ID $ID_LIKE " in *" debian "* | *" ubuntu "*) ;; *) echo "unsupported OS: $ID (Debian or Ubuntu needed)" >&2; exit 3 ;; esac
mkdir -p /root/mcp-guest
EOF
)

paired=() failed=()
for vmid in "${chosen[@]}"; do
	say "guest $vmid (${g_name[$vmid]})"
	if ! in_guest "$vmid" "$guest_script" >/dev/null; then
		echo "   skipped: could not prepare it (for a VM, is the QEMU guest agent installed and enabled?)" >&2
		failed+=("$vmid"); continue
	fi
	for f in install-guest.sh mcp-guest-read mcp-guest-ops; do put_file "$vmid" "$repo/guest/$f" "/root/mcp-guest/$f" >/dev/null; done
	args="--from $mcp_ip --read-key '$(cat "$out/ssh/mcp-read.pub")'"
	if is_ops "$vmid"; then args+=" --ops-key '$(cat "$out/ssh/mcp-ops.pub")'"; fi
	if ! in_guest "$vmid" "/root/mcp-guest/install-guest.sh $args" >/dev/null; then
		echo "   skipped: install-guest.sh failed" >&2
		failed+=("$vmid"); continue
	fi
	# Take the host key from inside the guest, not over the network: no trust-on-first-use.
	# The guest's address on the route towards the MCP server (not a Docker bridge or other interface).
	ip=$(in_guest "$vmid" "ip -o route get $mcp_ip | sed -n 's/.* src \\([^ ]*\\).*/\\1/p'" | tr -d '[:space:]')
	hostkey=$(in_guest "$vmid" "cat /etc/ssh/ssh_host_ed25519_key.pub" | awk '{print $1, $2}')
	[[ -n $ip && -n $hostkey ]] || { echo "   skipped: could not read its IP or SSH host key" >&2; failed+=("$vmid"); continue; }
	grep -v "^$ip " "$out/ssh/known_hosts" >"$out/ssh/known_hosts.new" || true
	echo "$ip $hostkey" >>"$out/ssh/known_hosts.new" && mv "$out/ssh/known_hosts.new" "$out/ssh/known_hosts"
	echo "$vmid $ip" >>"$out/guests.list.new"
	paired+=("$vmid")
	echo "   paired at $ip ($(is_ops "$vmid" && echo "read + approved changes" || echo "read only"))"
done

# Merge this run's guests with earlier runs (same VMID: newest wins).
touch "$out/guests.list"
cat "$out/guests.list" "$out/guests.list.new" 2>/dev/null | tac | sort -s -u -k1,1n >"$out/guests.list.tmp"
mv "$out/guests.list.tmp" "$out/guests.list" && rm -f "$out/guests.list.new"

# ---- config.toml ----
pve_ip=${node_ip[$local_node]:-$(hostname -I | awk '{print $1}')}
config=$out/config.toml
if [[ -f $config ]]; then
	# keep everything the user edited; rewrite only the generated guest list
	sed -i '/^# --- guests (generated by install.sh) ---$/,$d' "$config"
else
	sed -e "s|https://192.0.2.10:8006|https://$pve_ip:8006|" \
		-e '/^\[guests\./,$d' "$repo/config.example.toml" >"$config"
fi
{
	echo "# --- guests (generated by install.sh) ---"
	while read -r vmid ip; do printf '[guests.%s]\nhost = "%s"\n\n' "$vmid" "$ip"; done <"$out/guests.list"
} >>"$config"
# ---- server on this node ----
ask() { # ask <prompt> <var> [secret]
	local reply
	[[ -t 0 ]] || return 0
	if [[ ${3:-} == secret ]]; then read -rsp "$1: " reply; echo; else read -rp "$1: " reply; fi
	printf -v "$2" '%s' "$reply"
}
configure_telegram() {
	if [[ ! -s $out/secrets/telegram-bot-token ]]; then
		local token=
		if [[ -n $tg_token_file ]]; then token=$(<"$tg_token_file"); else ask "Telegram bot token (from @BotFather; input hidden)" token secret; fi
		[[ -z $token ]] || printf '%s\n' "$token" >"$out/secrets/telegram-bot-token"
	fi
	if grep -q '^chat_id = 123456789' "$config"; then
		[[ -n $tg_chat ]] || ask "Telegram chat id for approval requests" tg_chat
		[[ ! $tg_chat =~ ^-?[0-9]+$ ]] || sed -i "s/^chat_id = 123456789.*/chat_id = $tg_chat/" "$config"
	fi
	if grep -q '^approver_ids = \[123456789\]' "$config"; then
		[[ -n $tg_approver ]] || ask "Your Telegram user id (allowed to approve)" tg_approver
		[[ ! $tg_approver =~ ^[0-9]+$ ]] || sed -i "s/^approver_ids = \[123456789\].*/approver_ids = [$tg_approver]/" "$config"
	fi
	[[ -s $out/secrets/telegram-bot-token ]] && ! grep -q '^chat_id = 123456789\|^approver_ids = \[123456789\]' "$config"
}

if [[ $server == none ]]; then
	chmod -R go-rwx "$out"
	echo
	say "paired: ${paired[*]:-none}"
	((${#failed[@]} == 0)) || say "failed: ${failed[*]} (see the messages above; fix and run again)"
	cat <<EOF

The configuration is in $out. Next steps for a server on another machine:
  1. Fill in [telegram] in config.toml and put the bot token in secrets/telegram-bot-token.
  2. Copy the directory to that machine as /etc/mcp-proxmox-secure, e.g.
       scp -r $out root@$mcp_ip:/etc/mcp-proxmox-secure
     and set its ownership as the README says (Docker: uid 10001; systemd: user mcp-proxmox-secure).
  3. Create a client token there with: mcp-proxmox-secure new-client-token claude-code
  4. Start it with Docker Compose, systemd or as a local process.
EOF
	exit 0
fi

say "installing the server on this node"
id mcp-proxmox-secure &>/dev/null ||
	useradd --system --home-dir /var/lib/mcp-proxmox-secure --shell /usr/sbin/nologin mcp-proxmox-secure
python3 -c 'import ensurepip' 2>/dev/null || { apt-get update -qq && apt-get install -y -qq python3-venv >/dev/null; }
[[ -x /opt/mcp-proxmox-secure/bin/python ]] || python3 -m venv /opt/mcp-proxmox-secure
/opt/mcp-proxmox-secure/bin/pip install -q --upgrade "$repo"

client_token=
if ! sed -n '/^\[clients\]/,/^\[/p' "$config" | grep -q '= "[0-9a-f]\{64\}"'; then
	client_token=$(/opt/mcp-proxmox-secure/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))')
	digest=$(printf '%s' "$client_token" | sha256sum | cut -d' ' -f1)
	sed -i "/^\[clients\]/a claude-code = \"$digest\"" "$config"
fi
telegram_ready=0
if configure_telegram; then telegram_ready=1; fi

[[ $out == /etc/mcp-proxmox-secure ]] || sed -i "s|/etc/mcp-proxmox-secure|$out|g" "$config"
# root owns everything and the service group reads it; ssh wants private keys 0600 and owned by their user
chown -R root:mcp-proxmox-secure "$out"
find "$out" -type d -exec chmod 0750 {} +
find "$out" -type f -exec chmod 0640 {} +
chown mcp-proxmox-secure "$out/ssh/mcp-read" "$out/ssh/mcp-ops"
chmod 0600 "$out/ssh/mcp-read" "$out/ssh/mcp-ops"

unit=/etc/systemd/system/mcp-proxmox-secure.service
sed "s|/etc/mcp-proxmox-secure/config.toml|$out/config.toml|" "$repo/deploy/mcp-proxmox-secure.service" >"$unit"
systemctl daemon-reload
systemctl enable mcp-proxmox-secure >/dev/null 2>&1
if ((telegram_ready)); then systemctl restart mcp-proxmox-secure; fi

echo
say "paired: ${paired[*]:-none}"
((${#failed[@]} == 0)) || say "failed: ${failed[*]} (see the messages above; fix and run again)"
if ((telegram_ready)); then
	sleep 3
	if systemctl is-active --quiet mcp-proxmox-secure; then
		say "server running at http://$mcp_ip:8765/mcp (set tls_cert and tls_key in config.toml for HTTPS)"
	else
		say "the server did not start: journalctl -u mcp-proxmox-secure -n 50"
	fi
else
	say "Telegram is not configured yet: edit [telegram] in $config, then: systemctl start mcp-proxmox-secure"
fi
if [[ -n $client_token ]]; then
	cat <<EOF

Client token for claude-code (shown once, not stored):
  $client_token
Add the server to Claude Code with:
  claude mcp add --transport http proxmox http://$mcp_ip:8765/mcp --header "Authorization: Bearer $client_token"
EOF
fi

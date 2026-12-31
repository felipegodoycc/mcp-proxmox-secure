#!/bin/bash
# shellcheck disable=SC2016  # perl one-liners are single-quoted on purpose
# Interactive installer, run as root on any Proxmox VE node of the cluster.
#
# It creates the Proxmox user and tokens and the SSH identities, lists the cluster's
# guests so you can pick the ones to pair, installs the guest side in each of them
# (LXC through pct, VMs through the QEMU guest agent, on whichever node they run),
# writes the configuration and installs and starts the server: in an LXC that HA can move
# between nodes (recommended), on this node, or nowhere (you run it with Docker or locally).
#
#   ./pve/install.sh --server lxc                        # LXC: create one or reuse one, menus for the rest
#   ./pve/install.sh --server node                       # server on this node
#   ./pve/install.sh --server none --mcp-ip 192.0.2.70   # server elsewhere (Docker, local)
#
# Run it again, from any node, to pair more guests: keys, tokens and settings are reused.
set -euo pipefail

# Run without a checkout, e.g. bash -c "$(curl -fsSL .../pve/install.sh)": fetch the whole project
# (guest scripts, server source) at MCP_REF, default main, and run the installer from it.
self=${BASH_SOURCE[0]:-}
if [[ -z $self || ! -f $(dirname "$self")/../guest/mcp-guest-read ]]; then
	src=${MCP_SOURCE_URL:-https://github.com/felipegodoycc/mcp-proxmox-secure/archive/${MCP_REF:-main}.tar.gz}
	tmp=$(mktemp -d)
	trap 'rm -rf "$tmp"' EXIT
	echo "==> downloading $src"
	curl -fsSL "$src" | tar -xz -C "$tmp" --strip-components=1
	status=0
	bash "$tmp/pve/install.sh" "$@" || status=$?
	exit "$status"
fi

repo=$(cd "$(dirname "$self")/.." && pwd)
out='' server='' mcp_ip='' ct='' ct_ip='' ct_gw='' ct_bridge='' ct_storage='' ha='' replicate_to='' guests_arg='' ops_arg='' assume_yes=0
tg_token_file='' tg_chat='' tg_approver='' reconfigure='' rotate_tokens=0
add_guests=0 permissions='' node_maint='' create_lxc='' create_storage='' create_template_storage='' create_bridge='' add_client='' homeassistant='' ha_token_file='' ha_vmid=''
tls_domain='' tls_cf_token_file='' tls_cf_zone=''

usage() {
	sed -n '3,15p' "$repo/pve/install.sh" | sed 's/^# \{0,1\}//'
	cat <<'EOF'
Options:
  --server lxc|node|none     where the server runs (default: ask)
  --add-guests               select guests for an existing running MCP LXC
  --ct VMID                  with --server lxc: the LXC to use; created if it does not exist (default: ask)
  --ct-ip CIDR, --ct-gw IP   new LXC: static address (e.g. 192.0.2.70/24) and gateway
  --ct-bridge BR, --ct-storage S   new LXC: network bridge and root disk storage (default: ask, from this node's)
  --ha yes|no                with --server lxc: add the LXC to HA (default: ask)
  --replicate-to NODE|none   with --server lxc: ZFS replication of the LXC to that node (default: ask)
  --mcp-ip IP                with --server none: address the server reaches guests from
  --guests LIST              comma-separated VMIDs to pair, or "none" to only update (default: ask)
  --ops-guests LIST          VMIDs that also get the approval-only root user (default: ask; "none" for none)
  --telegram-token-file F    file holding the Telegram bot token (default: ask)
  --telegram-chat-id ID      chat where approval requests are posted (default: ask)
  --telegram-approver IDS    Telegram user ids allowed to approve, comma-separated (default: ask)
  --permissions LIST|all|none
                             what the MCP may do after your approval; it only exposes the matching tools (default:
                             explained and asked on the first run, then kept). Comma-separated, from:
                             power, snapshots, config, replication, ha-rules, cluster-shutdown, commands,
                             node-maintenance, grow-storage, create-lxc, pair-guests, node-commands.
                             What you leave out is revoked. "all" does not include node-commands (root shell
                             on the nodes): name it
  --reconfigure telegram|permissions
                             ask those settings again, showing the current ones
  --node-maintenance yes|no  the node-maintenance permission alone: upgrade Proxmox nodes, one at a time, after
                             approval. Adds a root SSH key on every node, pinned to mcp-node-ops
  --create-lxc yes|no        the create-lxc permission alone: create unprivileged LXC containers, after approval. Widens the ops token and adds a root SSH key on every
                             node, pinned to mcp-create-ops; see the README
  --create-storage S, --create-template-storage S, --create-bridge BR
                             the only storages (container disks, templates) and bridge it may use (default: ask)
  --add-client NAME          create a bearer token for one more MCP client (e.g. codex, n8n); it is shown once and
                             named in every approval message. Running it again for a NAME replaces its token
  --homeassistant URL|none   add Home Assistant OS through its REST API (e.g. http://192.0.2.30:8123), asking for
                             a long-lived access token of a dedicated user; "none" removes it. Kept on later runs
  --ha-token-file F          file holding that token (default: ask, input hidden)
  --ha-vmid VMID             the Home Assistant VM, for a snapshot before each change (default: ask; "none")
  --tls-domain NAME|none     with --server lxc: serve HTTPS as NAME (e.g. mcp.example.com) with a Let's Encrypt
                             certificate from a Cloudflare DNS challenge: nothing is exposed to the internet, and
                             acme.sh in the LXC renews it. Point NAME at the LXC's IP in your local DNS. "none" goes
                             back to plain HTTP. Kept on later runs
  --tls-cf-token-file F      file holding a Cloudflare API token with Zone > DNS > Edit on that zone (default: ask)
  --tls-cf-zone-id ID        the zone's id, from its Overview page in Cloudflare (default: ask)
  --rotate-tokens            replace the mcp@pve API tokens when their secrets are lost
  --out DIR                  with --server none: where to write the configuration (default /root/mcp-proxmox-secure-config)
  --yes                      do not ask for confirmation
EOF
}
die() { echo "error: $*" >&2; exit 1; }
say() { echo "==> $*"; }

while (($#)); do
	case $1 in
	--server) server=$2; shift 2 ;;
	--add-guests) add_guests=1; shift ;;
	--mcp-ip) mcp_ip=$2; shift 2 ;;
	--ct) ct=$2; shift 2 ;;
	--ct-ip) ct_ip=$2; shift 2 ;;
	--ct-gw) ct_gw=$2; shift 2 ;;
	--ct-bridge) ct_bridge=$2; shift 2 ;;
	--ct-storage) ct_storage=$2; shift 2 ;;
	--ha) ha=$2; shift 2 ;;
	--replicate-to) replicate_to=$2; shift 2 ;;
	--telegram-token-file) tg_token_file=$2; shift 2 ;;
	--telegram-chat-id) tg_chat=$2; shift 2 ;;
	--telegram-approver) tg_approver=$2; shift 2 ;;
	--reconfigure) reconfigure=$2; shift 2 ;;
	--rotate-tokens) rotate_tokens=1; shift ;;
	--add-client) add_client=$2; shift 2 ;;
	--permissions) permissions=$2; shift 2 ;;
	--node-maintenance) node_maint=$2; shift 2 ;;
	--create-lxc) create_lxc=$2; shift 2 ;;
	--create-storage) create_storage=$2; shift 2 ;;
	--create-template-storage) create_template_storage=$2; shift 2 ;;
	--create-bridge) create_bridge=$2; shift 2 ;;
	--homeassistant) homeassistant=$2; shift 2 ;;
	--ha-token-file) ha_token_file=$2; shift 2 ;;
	--ha-vmid) ha_vmid=$2; shift 2 ;;
	--tls-domain) tls_domain=$2; shift 2 ;;
	--tls-cf-token-file) tls_cf_token_file=$2; shift 2 ;;
	--tls-cf-zone-id) tls_cf_zone=$2; shift 2 ;;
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

ask() { # ask <prompt> <var> [default|secret]: leaves the variable alone without a terminal or on an empty reply
	local reply
	[[ -t 0 ]] || return 0
	if [[ ${3:-} == secret ]]; then read -rsp "$1: " reply; echo; else read -rp "$1${3:+ [$3]}: " reply; fi
	[[ ${3:-} == secret ]] || reply=${reply:-${3:-}}
	[[ -z $reply ]] || printf -v "$2" '%s' "$reply"
}

# valid <var> <regex> <what it must be> <prompt> [default]: asks again until the value matches
valid() {
	local -n v=$1
	until [[ $v =~ $2 ]]; do
		[[ -t 0 ]] || die "--${1//_/-} must be $3"
		[[ -z $v ]] || echo "  '$v' is not valid: it must be $3" >&2
		v=
		ask "$4" "$1" "${5:-}"
	done
}
case $reconfigure in
'' | telegram) ;;
permissions) [[ -t 0 || -n $permissions ]] || die "--reconfigure permissions needs a terminal: use --permissions LIST" ;;
*) die "--reconfigure accepts: telegram, permissions" ;;
esac
all_permissions=power,snapshots,config,replication,ha-rules,cluster-shutdown,commands,node-maintenance,grow-storage,create-lxc,pair-guests,node-commands
one="(${all_permissions//,/|})"
permissions=${permissions// /}
[[ -z $permissions || $permissions =~ ^(all|none|$one(,$one)*)$ ]] || die "--permissions must be all, none, or a list from: $all_permissions"
ipv4='([0-9]{1,3}\.){3}[0-9]{1,3}'

if ((add_guests)); then
	[[ -z $server || $server == lxc ]] || die "--add-guests requires --server lxc"
	server=lxc
fi

if [[ -z $server ]]; then
	[[ -t 0 ]] || die "no terminal for the menu: pass --server lxc|node|none"
	server=$(whiptail --title "mcp-proxmox-secure" --menu "Where should the MCP server run?" 14 76 3 \
		lxc "In an LXC that HA can move between nodes (recommended)" \
		node "On this node (simplest; down when this node is down)" \
		none "Elsewhere: only write the configuration" 3>&1 1>&2 2>&3) || exit 1
fi
if [[ -n $tls_domain ]]; then
	# shortcut: HTTPS setup only for the LXC server; for the others, set tls_cert and tls_key by hand
	[[ $server == lxc ]] || die "--tls-domain needs --server lxc"
	[[ $tls_domain == none || $tls_domain =~ ^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$ ]] ||
		die "--tls-domain must be a DNS name such as mcp.example.com, or none"
fi
case $server in
node) out=/etc/mcp-proxmox-secure ;;
none) out=${out:-/root/mcp-proxmox-secure-config} ;;
lxc)
	# The configuration lives in the LXC; this is a work copy. It is removed only once the LXC has it,
	# so a run that fails halfway keeps its new keys and token secrets for the next run to resume.
	work=${MCP_WORK_DIR:-/root/mcp-proxmox-secure-pending}
	install -d -m 0700 "$work"
	trap '[[ $? -eq 0 ]] && rm -rf "$work" || echo "(files of this run kept in $work for the next run)" >&2' EXIT
	out=$work/mcp-proxmox-secure
	;;
*) die "--server must be lxc, node or none" ;;
esac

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

# Run a command on a node: locally, or over the cluster's root SSH, with the options Proxmox itself uses
# (PVE::SSHInfo): each node publishes its host key in the cluster filesystem.
on_node() {
	local node=$1 opts=(-o BatchMode=yes -o HostKeyAlias="$1"); shift
	local known=${PVE_NODES_DIR:-/etc/pve/nodes}/$node/ssh_known_hosts
	[[ ! -f $known ]] || opts+=(-o UserKnownHostsFile="$known" -o GlobalKnownHostsFile=none)
	if [[ $node == "$local_node" ]]; then "$@"; else ssh "${opts[@]}" "root@${node_ip[$node]:-$node}" -- "$(printf '%q ' "$@")"; fi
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

# Start the server's LXC if needed and wait for its network; stop here, before any change, if it cannot.
start_ct() {
	local node=${g_node[$ct]}
	if ! on_node "$node" pct status "$ct" | grep -q running; then
		say "starting LXC $ct"
		on_node "$node" pct start "$ct" || die "LXC $ct does not start: see the error above (journalctl -u pve-container@$ct)"
	fi
	g_status[$ct]=running
	for _ in $(seq 30); do in_guest "$ct" "ip -o route get 1.1.1.1 >/dev/null 2>&1" 2>/dev/null && return 0; sleep 2; done
	die "LXC $ct is running but has no network: check its IP, gateway and bridge (pct config $ct)"
}

# What this node offers: active storages for a content type (ZFS first, it can be replicated), and bridges.
list_storages() {
	pvesh get "/nodes/$local_node/storage" --content "$1" --enabled 1 --output-format json |
		json 'for (sort { ($b->{type} eq "zfspool") <=> ($a->{type} eq "zfspool") || $a->{storage} cmp $b->{storage} }
			grep { $_->{active} } @{decode_json($_)}) { print "$_->{storage} ($_->{type})\n" }'
}
list_bridges() {
	pvesh get "/nodes/$local_node/network" --type any_bridge --output-format json |
		json 'print "$_->{iface}\n" for sort { $a->{iface} cmp $b->{iface} } @{decode_json($_)}'
}

# ---- where the server runs ----
new_ct=0
if [[ $server == lxc ]]; then
	if [[ -z $ct ]]; then
		ct_default=
		for vmid in "${!g_name[@]}"; do
			if [[ ${g_name[$vmid]} == mcp-proxmox-secure && ${g_type[$vmid]} == lxc ]]; then
				if ((add_guests)) && [[ -n $ct_default ]]; then
					die "multiple MCP LXCs found; specify the server with --ct"
				fi
				ct_default=$vmid
			fi
		done
		if ((add_guests)); then
			[[ -n $ct_default ]] || die "no MCP LXC found; specify an existing server with --ct"
			ct=$ct_default
		else
			ask "VMID of the LXC for the server (an existing one, or a free VMID to create it)" ct "${ct_default:-$(pvesh get /cluster/nextid)}"
		fi
	fi
	valid ct '^[0-9]+$' "a VMID" "VMID of the LXC for the server"
	if [[ -n ${g_type[$ct]:-} ]]; then
		[[ ${g_type[$ct]} == lxc ]] || die "guest $ct must be an LXC"
		start_ct
		# its address on the route towards this node: the one the guests will see
		mcp_ip=$(in_guest "$ct" "ip -o route get ${node_ip[$local_node]:-1.1.1.1} | sed -n 's/.* src \\([^ ]*\\).*/\\1/p'" | tr -d '[:space:]')
	else
		((add_guests == 0)) || die "--add-guests needs an existing running LXC; $ct does not exist"
		new_ct=1
		valid ct_ip "^$ipv4/([0-9]|[12][0-9]|3[0-2])\$" "an IPv4 address with its prefix length, e.g. 192.168.1.70/24" \
			"Static IP of the new LXC, with prefix (e.g. 192.168.1.70/24)"
		valid ct_gw "^$ipv4\$" "an IPv4 address, e.g. 192.168.1.1" "Gateway"
		# offer only what exists on this node
		mapfile -t storages < <(list_storages rootdir)
		mapfile -t bridges < <(list_bridges)
		((${#storages[@]})) || die "no active storage for container disks on $local_node"
		((${#bridges[@]})) || die "no network bridge on $local_node"
		names=$(printf '%s\n' "${storages[@]%% *}" | paste -sd'|')
		[[ -n $ct_bridge ]] || { ct_bridge=${bridges[0]}; ask "Network bridge (${bridges[*]})" ct_bridge "${bridges[0]}"; }
		valid ct_bridge "^($(printf '%s\n' "${bridges[@]}" | paste -sd'|'))\$" "one of: ${bridges[*]}" "Network bridge" "${bridges[0]}"
		[[ -n $ct_storage ]] || { ct_storage=${storages[0]%% *}; ask "Storage for its disk: ${storages[*]}" ct_storage "$ct_storage"; }
		valid ct_storage "^($names)\$" "one of: ${names//|/, }" "Storage for its disk" "${storages[0]%% *}"
		mcp_ip=${ct_ip%/*}
	fi
	if ((add_guests)); then
		in_guest "$ct" "test -f /etc/mcp-proxmox-secure/config.toml" ||
			die "LXC $ct has no MCP server configuration"
		ha=no replicate_to=none
	else
		[[ -n $ha ]] || { ha=yes; ask "Add the LXC to HA, so it restarts on another node if its node fails? (yes/no)" ha yes; }
	fi
	if [[ -z $replicate_to ]]; then
		replicate_to=none
		for n in "${!node_ip[@]}"; do [[ $n == "$local_node" ]] || { replicate_to=$n; break; }; done
		ask "Replicate the LXC's disk to node (ZFS only; none to skip)" replicate_to "$replicate_to"
	fi
elif [[ $server == node ]]; then
	mcp_ip=${node_ip[$local_node]:-}
fi
[[ $mcp_ip =~ ^[0-9a-fA-F.:]+$ ]] || die "--mcp-ip must be the IP address the MCP server reaches the guests from"

# ---- choose guests ----
running=()
for vmid in $(printf '%s\n' "${!g_type[@]}" | sort -n); do
	[[ ${g_status[$vmid]} == running && $vmid != "$ct" ]] && running+=("$vmid")
done

pick() { # pick <title> <default on|off> <vmids...> -> prints chosen VMIDs
	local title=$1 default=$2; shift 2
	local items=()
	for vmid in "$@"; do items+=("$vmid" "${g_name[$vmid]} (${g_type[$vmid]} on ${g_node[$vmid]})" "$default"); done
	whiptail --title "mcp-proxmox-secure" --separate-output --checklist "$title" 20 76 12 "${items[@]}" 3>&1 1>&2 2>&3
}

if [[ (-z $guests_arg || (-z $ops_arg && $guests_arg != none)) && ! -t 0 ]]; then
	die "no terminal for the menu: pass the VMIDs with --guests and --ops-guests"
fi
chosen=()
if [[ $guests_arg == none ]]; then
	:
elif [[ -n $guests_arg ]]; then
	mapfile -t chosen < <(tr ',' '\n' <<<"$guests_arg")
else
	selection=$(pick "Guests to pair now (leave all unmarked to only update; paired guests stay paired)" off "${running[@]}") || exit 1
	[[ -z $selection ]] || mapfile -t chosen <<<"$selection"
fi
for vmid in "${chosen[@]}"; do
	[[ -n ${g_type[$vmid]:-} ]] || die "guest $vmid does not exist"
	[[ ${g_status[$vmid]} == running ]] || die "guest $vmid is not running"
	[[ $vmid != "$ct" ]] || die "guest $vmid is the MCP server's own LXC"
done
((${#chosen[@]})) || echo "No new guests: the configuration and the server are only updated."

if [[ $ops_arg == none ]] || ((${#chosen[@]} == 0)); then
	ops=()
elif [[ -n $ops_arg ]]; then
	mapfile -t ops < <(tr ',' '\n' <<<"$ops_arg")
else
	ops_default=on
	((add_guests)) && ops_default=off
	selection=$(pick "Guests where approved changes may run (root, only after Telegram approval)" "$ops_default" "${chosen[@]}") || exit 1
	[[ -z $selection ]] || mapfile -t ops <<<"$selection"
fi
is_ops() { local v; for v in "${ops[@]}"; do [[ $v == "$1" ]] && return 0; done; return 1; }

# VMs are reached through the QEMU guest agent: without it the node has no way in, so it cannot install it either.
no_agent=()
for vmid in "${chosen[@]}"; do
	[[ ${g_type[$vmid]} == qemu ]] || continue
	on_node "${g_node[$vmid]}" qm guest cmd "$vmid" ping &>/dev/null || no_agent+=("$vmid")
done
if ((${#no_agent[@]})); then
	echo
	echo "These VMs have no QEMU guest agent running, so they cannot be paired yet: ${no_agent[*]}"
	enable=no
	ask "Turn on the agent option in their Proxmox config now (qm set --agent enabled=1; no reboot)? (yes/no)" enable no
	for vmid in "${no_agent[@]}"; do
		if [[ $enable == yes ]]; then on_node "${g_node[$vmid]}" qm set "$vmid" --agent enabled=1 >/dev/null && echo "  $vmid: agent option on"; fi
	done
	cat <<EOF
  For each of them:$([[ $enable == yes ]] || printf '\n    on its node:      qm set <vmid> --agent enabled=1')
    inside the VM:    apt install -y qemu-guest-agent && systemctl enable --now qemu-guest-agent
    then:             qm reboot <vmid>   (from Proxmox, not from inside: it adds the agent's device)
EOF
	reboot=no
	if [[ $enable == yes ]]; then
		ask "Once the package is installed inside them, reboot ${no_agent[*]} from Proxmox now and pair them in this run? (yes/no)" reboot no
	fi
	if [[ $reboot == yes ]]; then
		for vmid in "${no_agent[@]}"; do
			echo "  $vmid: rebooting"
			on_node "${g_node[$vmid]}" qm reboot "$vmid" --timeout 300 >/dev/null || echo "  $vmid: reboot failed" >&2
		done
		for vmid in "${no_agent[@]}"; do
			for _ in $(seq 36); do on_node "${g_node[$vmid]}" qm guest cmd "$vmid" ping &>/dev/null && break; sleep 5; done
		done
	fi
	keep=() still=()
	for vmid in "${chosen[@]}"; do
		if [[ " ${no_agent[*]} " != *" $vmid "* ]] ||
			{ [[ $reboot == yes ]] && on_node "${g_node[$vmid]}" qm guest cmd "$vmid" ping &>/dev/null; }; then
			keep+=("$vmid")
		else
			still+=("$vmid")
		fi
	done
	((${#still[@]} == 0)) || echo "  Not paired in this run (no agent answering): ${still[*]}. Run the installer again once they have it."
	chosen=("${keep[@]}")
fi

echo
if [[ $server == lxc ]]; then
	if ((add_guests)); then
		echo "MCP server:         LXC $ct at $mcp_ip (existing; HA and replication unchanged)"
	else
		echo "MCP server:         LXC $ct at $mcp_ip ($( ((new_ct)) && echo "new, on $local_node" || echo existing); HA: $ha; replication: $replicate_to)"
	fi
else
	echo "MCP server address: $mcp_ip"
	echo "Configuration dir:  $out"
fi
for vmid in "${chosen[@]}"; do
	printf '  %-6s %-24s %-5s on %-10s %s\n' "$vmid" "${g_name[$vmid]}" "${g_type[$vmid]}" "${g_node[$vmid]}" \
		"$(is_ops "$vmid" && echo "read + approved changes" || echo "read only")"
done
if ((!assume_yes)); then
	read -rp "Continue? [y/N] " answer
	[[ $answer == [yY]* ]] || exit 1
fi

# ---- the server's LXC ----
if ((new_ct)); then
	say "creating LXC $ct"
	pveam update >/dev/null || true
	case $(uname -m) in
		x86_64) template_arch=amd64 ;;
		aarch64|arm64) template_arch=arm64 ;;
		*) die "unsupported host architecture: $(uname -m)" ;;
	esac
	tpl=$(pveam available --section system | awk -v arch="$template_arch" '$2 ~ /^debian-13-standard_/ && $3 == arch {print $2}' | sort -V | tail -1)
	[[ -n $tpl ]] || die "no Debian 13 template for $template_arch found with pveam available"
	# shortcut: the template goes to the "local" storage of default installs; add an option if someone lacks it
	pveam list local | grep -q "$tpl" || pveam download local "$tpl" >/dev/null
	pct create "$ct" "local:vztmpl/$tpl" --hostname mcp-proxmox-secure --unprivileged 1 --features nesting=1 \
		--cores 1 --memory 512 --swap 256 --rootfs "$ct_storage:4" --onboot 1 \
		--net0 "name=eth0,bridge=$ct_bridge,ip=$ct_ip,gw=$ct_gw" >/dev/null
	g_type[$ct]=lxc g_node[$ct]=$local_node g_status[$ct]=stopped g_name[$ct]=mcp-proxmox-secure
	start_ct
fi
if [[ $server == lxc ]]; then
	if in_guest "$ct" "test -f /etc/mcp-proxmox-secure/config.toml"; then
		say "reading the current configuration from LXC $ct"
		rm -rf "$out"
		on_node "${g_node[$ct]}" pct exec "$ct" -- tar -C /etc -cz mcp-proxmox-secure | tar -xz -C "$work"
	elif [[ -f $out/config.toml ]]; then
		say "resuming with the keys and tokens of the previous, unfinished run ($work)"
	fi
fi

# ---- node side: directory, SSH identities, Proxmox tokens, CA ----
install -d -m 0700 "$out" "$out/secrets" "$out/ssh"
# ---- permissions: explained and asked on the first run or with --reconfigure permissions, then kept ----
cur_permissions() { # what the current configuration has; before this choice existed, everything up to commands
	local cur=power,snapshots,config,replication,ha-rules,cluster-shutdown,commands
	if grep -q '^\[permissions\]$' "$out/config.toml" 2>/dev/null; then
		# tolerant of hand edits: spacing, several lines, comments
		cur=$(perl -0777 -ne '/^\[permissions\]\n(?:\s*#.*\n|\s*\n)*granted\s*=\s*\[([^\]]*)\]/m or exit 1; print join ",", $1 =~ /["\x27]([a-z-]+)["\x27]/g' "$out/config.toml") ||
			die "cannot read [permissions] in $out/config.toml: it must hold granted = [...]"
	fi
	! grep -q '^\[nodes\]$' "$out/config.toml" 2>/dev/null || cur+=,node-maintenance
	! grep -q '^\[grow\]$' "$out/config.toml" 2>/dev/null || cur+=,grow-storage
	! grep -q '^\[create\]$' "$out/config.toml" 2>/dev/null || cur+=,create-lxc
	! grep -q '^\[pair\]$' "$out/config.toml" 2>/dev/null || cur+=,pair-guests
	! grep -q '^\[shell\]$' "$out/config.toml" 2>/dev/null || cur+=,node-commands
	echo "${cur#,}"
}
has() { [[ ,$permissions, == *,"$1",* ]]; }
if [[ -z $permissions ]]; then
	permissions=$(cur_permissions)
	permissions=${permissions:-none}
	if [[ -t 0 && (! -f $out/config.toml || $reconfigure == permissions) ]]; then
		cat <<'EOF'

Permissions: what the MCP may do. Reading (status, logs, configuration) is always on. Except for starting a
guest and taking a snapshot, every action also needs your approval in Telegram. The MCP only exposes the tools
of what you grant. "Risk" is what someone who took over the server could do without your approval.

  power             Start, shut down and reboot guests.
                    Needs VM.PowerMgmt on /vms. Risk: stop any guest.
  snapshots         Take snapshots, roll back, and snapshot a guest before each approved change.
                    Needs VM.Snapshot and VM.Snapshot.Rollback on /vms. Without it changes have NO automatic
                    way back. Risk: roll a guest back, losing later data.
  config            Change CPU, memory, network, options and disk size of guests; list guest disks in storages.
                    Needs VM.Config.* on /vms. Risk: break the configuration of any guest.
  replication       Create replication jobs and run them now.
                    Needs VM.Replicate on /vms. Risk: fill the storage of the target node.
  ha-rules          Decide on which nodes HA runs each guest.
                    Needs Sys.Console on / (not on the nodes). Risk: move or stop HA guests.
  cluster-shutdown  Planned power-off of the whole cluster, and restoring HA afterwards.
                    Needs Sys.PowerMgmt on /nodes and Sys.Console on /. Risk: power off every node.
  commands          Inside the guests you choose: restart services and containers, upgrade packages, run commands.
                    Needs an SSH key that is root in those guests. Risk: root in all of them.
  node-maintenance  Upgrade the Proxmox nodes, one at a time.
                    Needs a root SSH key on every node, pinned to one script. Risk: upgrade and reboot nodes.
  grow-storage      Grow a ZFS pool that sits on an LVM volume, from the unassigned space of its volume group.
                    Needs the same root SSH key and script as node-maintenance. NOT reversible: a pool cannot
                    shrink. Risk: give ZFS all of that space but a 5% reserve.
  create-lxc        Create unprivileged containers and pair them.
                    Needs VM.Allocate on its own pool, space on one storage, one bridge, and a root SSH key on
                    every node, pinned to one script. Risk: fill that storage; root in the containers it created.
  pair-guests       Pair containers that already exist (not only those it created), without this installer.
                    Needs the same root SSH key and script as create-lxc. Risk: with commands, root in EVERY
                    unprivileged container of the cluster; without it, their status and logs.
  node-commands     Run any command as root on the Proxmox nodes themselves. Not included in "all": name it.
                    Needs an UNRESTRICTED root SSH key on every node. No snapshot, no automatic way back.
                    Risk: total. Root on every node, and so every guest, disk and backup they can reach.

EOF
		ask "Permissions (all, none, or a comma-separated list)" permissions "$permissions"
		valid permissions "^(all|none|$one(, *$one)*)\$" "all, none, or a list from: $all_permissions" "Permissions"
		permissions=${permissions// /}
	fi
fi
# "all" never implies a root shell on the hypervisors
case $permissions in all) permissions=${all_permissions%,node-commands} ;; none) permissions='' ;; esac
create_clean=$([[ $create_lxc != no && $(cur_permissions) != *@(create-lxc|pair-guests)* ]] || echo 1) # asked to turn it off, or it was on
# the single-permission flags win over the list
[[ -n $node_maint ]] || node_maint=$(has node-maintenance && echo yes || echo no)
[[ -n $create_lxc ]] || create_lxc=$(has create-lxc && echo yes || echo no)
valid node_maint '^(yes|no)$' "yes or no" "Node maintenance (yes/no)"
valid create_lxc '^(yes|no)$' "yes or no" "LXC creation (yes/no)"
granted=()
for p in ${all_permissions//,/ }; do
	[[ $p == @(node-maintenance|grow-storage|create-lxc|pair-guests|node-commands) ]] || ! has "$p" || granted+=("$p")
done
MCP_PERMISSIONS=$(IFS=, && echo "${granted[*]}")
export MCP_PERMISSIONS
keys=(mcp-read)
if has commands; then
	keys+=(mcp-ops)
	if [[ ! -f $out/ssh/mcp-ops && -s $out/guests.list ]]; then
		say "commands: new SSH key. Pair again, with --ops-guests, every guest where approved commands should run"
	fi
else
	((${#ops[@]} == 0)) || say "without the commands permission, guests are paired read-only"
	ops=()
	if [[ -f $out/ssh/mcp-ops ]]; then
		say "commands: deleting the MCP's root key; to remove its public half from a guest too, pair it again (read only)"
		rm -f "$out/ssh/mcp-ops" "$out/ssh/mcp-ops.pub"
	fi
fi
for k in "${keys[@]}"; do
	[[ -f $out/ssh/$k ]] || ssh-keygen -q -t ed25519 -N '' -C "$k" -f "$out/ssh/$k"
done
# ---- LXC creation (opt-in) ----
cur_create() { sed -n '/^\[create\]$/,/^$/s/^'"$1"' = "\(.*\)"$/\1/p' "$out/config.toml" 2>/dev/null || true; }
if [[ $create_lxc == yes ]]; then
	one_of() { # one_of <var> <prompt> <choices...>: no silent default, the answer becomes a permission
		local names; names=$(printf '%s\n' "${@:3}" | paste -sd'|')
		[[ -n $names ]] || die "nothing on $local_node to choose for: $2"
		valid "$1" "^(${names//./\\.})\$" "one of: ${names//|/, }" "$2" "$3"
	}
	create_storage=${create_storage:-$(cur_create storage)}
	create_template_storage=${create_template_storage:-$(cur_create template_storage)}
	create_bridge=${create_bridge:-$(cur_create bridge)}
	mapfile -t choices < <(list_storages rootdir | cut -d' ' -f1)
	one_of create_storage "Storage for the disks of new containers" "${choices[@]}"
	mapfile -t choices < <(list_storages vztmpl | cut -d' ' -f1)
	one_of create_template_storage "Storage for container templates" "${choices[@]}"
	mapfile -t choices < <(list_bridges)
	one_of create_bridge "Network bridge of new containers" "${choices[@]}"
	export MCP_CREATE_STORAGE=$create_storage MCP_CREATE_TEMPLATE_STORAGE=$create_template_storage MCP_CREATE_BRIDGE=$create_bridge
else
	unset MCP_CREATE_STORAGE MCP_CREATE_TEMPLATE_STORAGE MCP_CREATE_BRIDGE
fi
if [[ $node_maint == yes || $create_lxc == yes ]] || has grow-storage || has pair-guests || has node-commands; then
	for n in "${!node_ip[@]}"; do # before changing anything
		on_node "$n" true </dev/null || die "no root SSH from $local_node to $n, needed to install the node scripts. Nothing was changed. Try: pvecm updatecerts (on $n, then here)"
	done
fi
# Every run: creates what is missing and brings the roles and ACLs up to date (new versions may add
# privileges, e.g. VM.Replicate). Existing tokens are kept.
say "Proxmox user, roles and API tokens"
OUT_DIR=$out "$repo/pve/setup-pve-token.sh"
if [[ ! -s $out/secrets/pve-read-token || ! -s $out/secrets/pve-ops-token ]]; then
	# the tokens exist but nobody has their secrets any more (e.g. an earlier run failed halfway)
	echo "The mcp@pve API tokens already exist, but their secrets are not in this configuration."
	echo "Replacing them stops any other mcp-proxmox-secure server that still uses them."
	if ((!rotate_tokens)); then
		answer=no
		ask "Replace the tokens now? (yes/no)" answer no
		[[ $answer == yes ]] || die "keeping the tokens; run with --rotate-tokens, or remove them (pveum user token remove mcp@pve read|ops)"
	fi
	for t in read ops; do [[ -s $out/secrets/pve-$t-token ]] || pveum user token remove mcp@pve "$t"; done
	OUT_DIR=$out "$repo/pve/setup-pve-token.sh"
	[[ -s $out/secrets/pve-read-token && -s $out/secrets/pve-ops-token ]] || die "could not create the API tokens"
	say "API tokens replaced"
fi
cp "${PVE_ROOT_CA:-/etc/pve/pve-root-ca.pem}" "$out/pve-root-ca.pem"
touch "$out/ssh/known_hosts"

# known_host <ip> <"type key">: pin a host key read from the host itself (no trust-on-first-use)
known_host() {
	grep -v "^$1 " "$out/ssh/known_hosts" >"$out/ssh/known_hosts.new" || true
	echo "$1 $2" >>"$out/ssh/known_hosts.new" && mv "$out/ssh/known_hosts.new" "$out/ssh/known_hosts"
}

# ---- node maintenance and growing storage (opt-in): a root key on the nodes that can only run mcp-node-ops ----
root=${MCP_NODE_ROOT:-} # tests install into a scratch directory
node_ops=()
[[ $node_maint == no ]] || node_ops+=(maintenance)
! has grow-storage || node_ops+=(storage)
if ((${#node_ops[@]})); then
	[[ -f $out/ssh/mcp-node ]] || ssh-keygen -q -t ed25519 -N '' -C mcp-node -f "$out/ssh/mcp-node"
	key_line="command=\"/usr/local/sbin/mcp-node-ops ${node_ops[*]}\",restrict,from=\"$mcp_ip\" $(cat "$out/ssh/mcp-node.pub")"
fi
for n in $(printf '%s\n' "${!node_ip[@]}" | sort); do
	# drop an earlier line first (with sed --follow-symlinks: on PVE it may be the cluster-wide file in /etc/pve/priv)
	setup="touch $root/root/.ssh/authorized_keys && sed -i --follow-symlinks '/ mcp-node\$/d' $root/root/.ssh/authorized_keys"
	if ((${#node_ops[@]})); then
		say "node $n: installing mcp-node-ops"
		setup+=" && echo '$(base64 -w0 "$repo/pve/mcp-node-ops")' | base64 -d >$root/usr/local/sbin/mcp-node-ops"
		setup+=" && chmod 0755 $root/usr/local/sbin/mcp-node-ops"
		if [[ $node_maint == yes ]]; then
			setup+=" && echo '$(base64 -w0 "$repo/pve/mcp-node-resume.service")' | base64 -d >$root/etc/systemd/system/mcp-node-resume.service"
			setup+=" && systemctl daemon-reload && systemctl enable mcp-node-resume.service >/dev/null 2>&1"
		fi
		setup+=" && echo '$key_line' >>$root/root/.ssh/authorized_keys"
		on_node "$n" bash -c "$setup" || die "could not set up mcp-node-ops on $n"
		hostkey=$(on_node "$n" cat "$root/etc/ssh/ssh_host_ed25519_key.pub" | awk '{print $1, $2}')
		[[ -n $hostkey ]] || die "could not read the SSH host key of node $n"
		known_host "${node_ip[$n]}" "$hostkey"
	elif grep -qE '^\[(nodes|grow)\]' "$out/config.toml" 2>/dev/null; then
		say "node $n: removing the mcp-node key"
		on_node "$n" bash -c "$setup" || echo "   could not remove it from $n: delete the line ending in mcp-node in /root/.ssh/authorized_keys" >&2
	fi
done

# like mcp-ops: without its private half, a line left in a node that could not be reached is of no use
((${#node_ops[@]})) || rm -f "$out/ssh/mcp-node" "$out/ssh/mcp-node.pub"

# ---- LXC creation and pairing: a root key on the nodes that can only run mcp-create-ops ----
create_ops=()
[[ $create_lxc == no ]] || create_ops+=(create)
! has pair-guests || create_ops+=(pair)
if ((${#create_ops[@]})); then
	[[ -f $out/ssh/mcp-create ]] || ssh-keygen -q -t ed25519 -N '' -C mcp-create -f "$out/ssh/mcp-create"
	stage=$(mktemp -d)
	cp "$repo/pve/mcp-create-ops" "$repo"/guest/{install-guest.sh,mcp-guest-read,mcp-guest-ops} "$out/ssh/mcp-read.pub" "$stage"
	if has commands; then cp "$out/ssh/mcp-ops.pub" "$stage"; fi
	echo "$mcp_ip" >"$stage/from"
	key_line="command=\"/usr/local/sbin/mcp-create-ops ${create_ops[*]}\",restrict,from=\"$mcp_ip\" $(cat "$out/ssh/mcp-create.pub")"
fi
lib=$root/usr/local/lib/mcp-create
for n in $(printf '%s\n' "${!node_ip[@]}" | sort); do
	setup="touch $root/root/.ssh/authorized_keys && sed -i --follow-symlinks '/ mcp-create\$/d' $root/root/.ssh/authorized_keys"
	if ((${#create_ops[@]})); then
		say "node $n: installing mcp-create-ops"
		setup+=" && rm -rf $lib && mkdir -p $lib && tar -xz --no-same-owner -C $lib && chmod 0755 $lib"
		setup+=" && install -m 0755 $lib/mcp-create-ops $root/usr/local/sbin/mcp-create-ops && echo '$key_line' >>$root/root/.ssh/authorized_keys"
		tar -C "$stage" -cz . | on_node "$n" bash -c "$setup" || die "could not set up mcp-create-ops on $n"
		hostkey=$(on_node "$n" cat "$root/etc/ssh/ssh_host_ed25519_key.pub" | awk '{print $1, $2}')
		[[ -n $hostkey ]] || die "could not read the SSH host key of node $n"
		known_host "${node_ip[$n]}" "$hostkey"
	elif [[ -n $create_clean ]]; then
		say "node $n: removing the mcp-create key"
		on_node "$n" bash -c "$setup && rm -rf $lib $root/usr/local/sbin/mcp-create-ops" ||
			echo "   could not remove it from $n: delete the line ending in mcp-create in /root/.ssh/authorized_keys" >&2
	fi
done
if ((${#create_ops[@]})); then rm -rf "$stage"; else rm -f "$out/ssh/mcp-create" "$out/ssh/mcp-create.pub"; fi

# ---- commands on the nodes: a root key that runs anything, logging it to the node's journal ----
if has node-commands; then
	[[ -f $out/ssh/mcp-shell ]] || ssh-keygen -q -t ed25519 -N '' -C mcp-shell -f "$out/ssh/mcp-shell"
	key_line="command=\"/usr/local/sbin/mcp-node-shell \\\"\$SSH_ORIGINAL_COMMAND\\\"\",restrict,from=\"$mcp_ip\" $(cat "$out/ssh/mcp-shell.pub")"
fi
for n in $(printf '%s\n' "${!node_ip[@]}" | sort); do
	setup="touch $root/root/.ssh/authorized_keys && sed -i --follow-symlinks '/ mcp-shell\$/d' $root/root/.ssh/authorized_keys"
	if has node-commands; then
		say "node $n: installing mcp-node-shell"
		setup+=" && echo '$(base64 -w0 "$repo/guest/mcp-guest-ops")' | base64 -d >$root/usr/local/sbin/mcp-node-shell"
		setup+=" && chmod 0755 $root/usr/local/sbin/mcp-node-shell && echo '$key_line' >>$root/root/.ssh/authorized_keys"
		on_node "$n" bash -c "$setup" || die "could not set up mcp-node-shell on $n"
		hostkey=$(on_node "$n" cat "$root/etc/ssh/ssh_host_ed25519_key.pub" | awk '{print $1, $2}')
		[[ -n $hostkey ]] || die "could not read the SSH host key of node $n"
		known_host "${node_ip[$n]}" "$hostkey"
	elif [[ -f $out/ssh/mcp-shell ]] || grep -q '^\[shell\]' "$out/config.toml" 2>/dev/null; then
		say "node $n: removing the mcp-shell key"
		on_node "$n" bash -c "$setup && rm -f $root/usr/local/sbin/mcp-node-shell" ||
			echo "   could not remove it from $n: delete the line ending in mcp-shell in /root/.ssh/authorized_keys" >&2
	fi
done
has node-commands || rm -f "$out/ssh/mcp-shell" "$out/ssh/mcp-shell.pub"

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
	known_host "$ip" "$hostkey"
	echo "$vmid $ip" >>"$out/guests.list.new"
	paired+=("$vmid")
	echo "   paired at $ip ($(is_ops "$vmid" && echo "read + approved changes" || echo "read only"))"
done

# Merge this run's guests with earlier runs (same VMID: newest wins).
touch "$out/guests.list" "$out/guests.list.new"
cat "$out/guests.list" "$out/guests.list.new" 2>/dev/null | tac | sort -s -u -k1,1n >"$out/guests.list.tmp"
mv "$out/guests.list.tmp" "$out/guests.list" && rm -f "$out/guests.list.new"

# ---- config.toml ----
config=$out/config.toml
if [[ -f $config ]]; then
	# keep everything the user edited; rewrite only the generated guest list
	sed -i '/^# --- guests (generated by install.sh) ---$/,$d' "$config"
	perl -0777 -pi -e 's/^\[permissions\]\n(?:\s*#.*\n|\s*\n)*granted\s*=\s*\[[^\]]*\].*\n?//m' "$config" # one written by hand: it was read above and is generated below
	# the same for the other generated sections: twice in the file is invalid TOML, and the server would not start
	perl -0777 -pi -e 's/^\[(?:nodes|grow|create|pair|shell)(?:\.hosts)?\][^\n]*\n(?:(?:\s*#.*\n|\s*\n)*[^\S\n]*[\w"-]+\s*=.*\n)*//mg' "$config"
else
	# every node's API, this node first: the server moves on to the next one if a node is down
	urls="\"https://${node_ip[$local_node]}:8006\""
	for n in "${!node_ip[@]}"; do [[ $n == "$local_node" ]] || urls+=", \"https://${node_ip[$n]}:8006\""; done
	sed -e "s|^url = .*|url = [$urls]|" -e '/^\[guests\./,$d' "$repo/config.example.toml" >"$config"
fi
# ---- Home Assistant (optional): its section sits above the generated part, so later runs keep it ----
if [[ -n $homeassistant ]]; then
	sed -i '/^\[homeassistant\]$/,/^$/d' "$config"
	if [[ $homeassistant == none ]]; then
		rm -f "$out/secrets/homeassistant-token"
		say "Home Assistant removed"
	else
		valid homeassistant '^https?://[^/ "]+(/[^ "]*)?$' "a URL such as http://192.0.2.30:8123" "Home Assistant URL"
		homeassistant=${homeassistant%/}
		ha_token=
		if [[ -n $ha_token_file ]]; then
			ha_token=$(<"$ha_token_file")
		elif [[ ! -s $out/secrets/homeassistant-token ]]; then
			ask "Home Assistant long-lived access token of a dedicated user (Profile > Security; input hidden)" ha_token secret
			[[ -n $ha_token ]] || die "--homeassistant needs a token (--ha-token-file or typed when asked)"
		else
			ask "Home Assistant token (input hidden; empty keeps the current one)" ha_token secret
		fi
		[[ -z $ha_token ]] || (umask 077 && printf '%s\n' "$ha_token" >"$out/secrets/homeassistant-token")
		[[ -n $ha_vmid ]] || ask "VMID of the Home Assistant VM, for a snapshot before each change (none to skip)" ha_vmid none
		[[ -n $ha_vmid ]] || ha_vmid=none
		valid ha_vmid '^([1-9][0-9]{2,8}|none)$' "a VMID or none" "VMID of the Home Assistant VM"
		{
			printf '[homeassistant]\nurl = "%s"\ntoken_file = "/etc/mcp-proxmox-secure/secrets/homeassistant-token"\n' "$homeassistant"
			[[ $ha_vmid == none ]] || printf 'vmid = %s\n' "$ha_vmid"
			echo
		} >>"$config"
		if [[ -z ${MCP_INSTALL_TEST:-} ]] && command -v curl >/dev/null; then
			# the header goes through a file, so the token does not show up in the process list
			hdr=$(mktemp) && printf 'Authorization: Bearer %s\n' "$(<"$out/secrets/homeassistant-token")" >"$hdr"
			if curl -fsS -m 10 -H @"$hdr" "$homeassistant/api/" >/dev/null; then
				say "Home Assistant API reachable from this node with that token"
			else
				say "WARNING: could not reach $homeassistant/api/ with that token from this node; check the URL and token"
			fi
			rm -f "$hdr"
		fi
	fi
fi
{
	echo "# --- guests (generated by install.sh) ---"
	printf '[permissions]\ngranted = [%s]\n\n' "$([[ -z ${granted[*]} ]] || printf '"%s"\n' "${granted[@]}" | paste -sd,)"
	if [[ $node_maint == yes ]]; then
		printf '[nodes]\nssh_key = "/etc/mcp-proxmox-secure/ssh/mcp-node"\n\n[nodes.hosts]\n'
		for n in $(printf '%s\n' "${!node_ip[@]}" | sort); do printf '%s = "%s"\n' "$n" "${node_ip[$n]}"; done
		echo
	fi
	if has grow-storage; then
		printf '[grow]\nssh_key = "/etc/mcp-proxmox-secure/ssh/mcp-node"\n\n[grow.hosts]\n'
		for n in $(printf '%s\n' "${!node_ip[@]}" | sort); do printf '%s = "%s"\n' "$n" "${node_ip[$n]}"; done
		echo
	fi
	if [[ $create_lxc == yes ]]; then
		printf '[create]\nssh_key = "/etc/mcp-proxmox-secure/ssh/mcp-create"\n'
		printf 'storage = "%s"\ntemplate_storage = "%s"\nbridge = "%s"\n\n[create.hosts]\n' "$create_storage" "$create_template_storage" "$create_bridge"
		for n in $(printf '%s\n' "${!node_ip[@]}" | sort); do printf '%s = "%s"\n' "$n" "${node_ip[$n]}"; done
		echo
	fi
	if has pair-guests; then
		printf '[pair]\nssh_key = "/etc/mcp-proxmox-secure/ssh/mcp-create"\n\n[pair.hosts]\n'
		for n in $(printf '%s\n' "${!node_ip[@]}" | sort); do printf '%s = "%s"\n' "$n" "${node_ip[$n]}"; done
		echo
	fi
	if has node-commands; then
		printf '[shell]\nssh_key = "/etc/mcp-proxmox-secure/ssh/mcp-shell"\n\n[shell.hosts]\n'
		for n in $(printf '%s\n' "${!node_ip[@]}" | sort); do printf '%s = "%s"\n' "$n" "${node_ip[$n]}"; done
		echo
	fi
	while read -r vmid ip; do printf '[guests.%s]\nhost = "%s"\n\n' "$vmid" "$ip"; done <"$out/guests.list"
} >>"$config"
# ---- client token and Telegram ----
# One token per client, so each approval message says which client asked: claude-code on the first run,
# more with --add-client NAME.
client_token='' client_name=''
if [[ -n $add_client ]]; then
	valid add_client '^[a-z][a-z0-9_-]{0,31}$' "a short lowercase name, e.g. codex" "Client name"
	client_name=$add_client
elif ! sed -n '/^\[clients\]/,/^\[/p' "$config" | grep -q '= "[0-9a-f]\{64\}"'; then
	client_name=claude-code
fi
if [[ -n $client_name ]]; then
	client_token=$(head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n')
	digest=$(printf '%s' "$client_token" | sha256sum | cut -d' ' -f1)
	sed -i "/^$client_name = \"[0-9a-f]\{64\}\"/d" "$config"
	sed -i "/^\[clients\]/a $client_name = \"$digest\"" "$config"
fi
# Asked when missing or with --reconfigure telegram; flags always apply. 123456789 is the example's placeholder.
cur_chat=$(sed -n 's/^chat_id = \(-\{0,1\}[0-9]*\).*/\1/p' "$config")
cur_appr=$(sed -n 's/^approver_ids = \[\([0-9, ]*\)\].*/\1/p' "$config" | tr -d ' ')
[[ $cur_chat != 123456789 ]] || cur_chat=
[[ $cur_appr != 123456789 ]] || cur_appr=
token=
if [[ -n $tg_token_file ]]; then
	token=$(<"$tg_token_file")
elif [[ ! -s $out/secrets/telegram-bot-token ]]; then
	ask "Telegram bot token (from @BotFather; input hidden)" token secret
elif [[ $reconfigure == telegram ]]; then
	ask "Telegram bot token (input hidden; empty keeps the current one)" token secret
fi
[[ -z $token ]] || printf '%s\n' "$token" >"$out/secrets/telegram-bot-token"
if [[ -z $tg_chat && (-z $cur_chat || $reconfigure == telegram) ]]; then
	tg_chat=$cur_chat
	ask "Telegram chat id for approval requests" tg_chat "$cur_chat"
fi
if [[ -n $tg_chat ]]; then
	valid tg_chat '^-?[0-9]+$' "a Telegram chat id (a number, negative for groups)" "Telegram chat id for approval requests"
	sed -i "s/^chat_id = .*/chat_id = $tg_chat/" "$config"
fi
if [[ -z $tg_approver && (-z $cur_appr || $reconfigure == telegram) ]]; then
	tg_approver=$cur_appr
	ask "Telegram user ids allowed to approve, comma-separated" tg_approver "$cur_appr"
fi
if [[ -n $tg_approver ]]; then
	tg_approver=${tg_approver// /}
	valid tg_approver '^[0-9]+(,[0-9]+)*$' "Telegram user ids, comma-separated" "Telegram user ids allowed to approve"
	sed -i "s/^approver_ids = .*/approver_ids = [${tg_approver//,/, }]/" "$config"
fi

# ---- install the server ----
case $server in
none)
	chmod -R go-rwx "$out"
	cat <<EOF

The configuration is in $out. Next steps for a server on another machine:
  1. Check [telegram] in config.toml and secrets/telegram-bot-token.
  2. Copy the directory to that machine as /etc/mcp-proxmox-secure, e.g.
       scp -r $out root@$mcp_ip:/etc/mcp-proxmox-secure
     and set its ownership as the README says (Docker: uid 10001; systemd: user mcp-proxmox-secure).
  3. Start it with Docker Compose, systemd or as a local process.
EOF
	;;
node)
	say "installing the server on this node"
	"$repo/pve/install-server.sh" "$repo" "$out"
	;;
lxc)
	say "installing the server in LXC $ct"
	node=${g_node[$ct]}
	# source and configuration go into the LXC through pct's stdin, then it installs itself there
	tar -C "$repo" --exclude=.git --exclude=.venv --exclude=__pycache__ -cz . |
		on_node "$node" pct exec "$ct" -- bash -c 'rm -rf /root/mcp-proxmox-secure-src && mkdir -p /root/mcp-proxmox-secure-src && tar -xz -C /root/mcp-proxmox-secure-src'
	tar -C "$work" -cz mcp-proxmox-secure |
		on_node "$node" pct exec "$ct" -- bash -c 'rm -rf /etc/mcp-proxmox-secure.new && mkdir /etc/mcp-proxmox-secure.new && tar -xz -C /etc/mcp-proxmox-secure.new && rm -rf /etc/mcp-proxmox-secure && mv /etc/mcp-proxmox-secure.new/mcp-proxmox-secure /etc/mcp-proxmox-secure && rmdir /etc/mcp-proxmox-secure.new'
	in_guest "$ct" "/root/mcp-proxmox-secure-src/pve/install-server.sh /root/mcp-proxmox-secure-src /etc/mcp-proxmox-secure"
	if [[ $replicate_to != none && $replicate_to != "$node" ]]; then
		if pvesr list | grep -q "^$ct-" && ((new_ct)); then
			# a job left from an earlier guest with this VMID: its copy on the target has no snapshot in common
			# with the new disk, so it would fail with "No common base snapshot"
			say "WARNING: replication job $(pvesr list | awk -v p="^$ct-" '$1 ~ p {print $1}' | paste -sd' ') is left from an earlier guest $ct."
			echo "   Remove it (pvesr delete <job>; this also deletes the old copy on the target), then create a new one:"
			echo "   pvesr create-local-job $ct-0 $replicate_to --schedule '*/15'   (or ask the MCP: replication_create)"
		elif pvesr list | grep -q "^$ct-"; then
			say "replication of LXC $ct already configured"
		elif pvesr create-local-job "$ct-0" "$replicate_to" --schedule '*/15'; then
			say "replicating LXC $ct to $replicate_to every 15 minutes"
		else
			say "could not set up replication (is its disk on ZFS?): HA can only restart it where its disk is"
		fi
	fi
	if [[ $tls_domain == none ]]; then
		on_node "$node" pct exec "$ct" -- bash -c "/root/mcp-proxmox-secure-src/pve/setup-tls.sh none" </dev/null ||
			die "could not switch the server back to HTTP"
	elif [[ -n $tls_domain ]]; then
		cf=''
		if ! in_guest "$ct" "test -s /root/.acme.sh/${tls_domain}_ecc/fullchain.cer"; then
			if [[ -n $tls_cf_token_file ]]; then cf=$(<"$tls_cf_token_file"); else
				ask "Cloudflare API token (Zone > DNS > Edit on the zone of $tls_domain; input hidden)" cf secret
			fi
			[[ -n $cf ]] || die "--tls-domain needs a Cloudflare API token (--tls-cf-token-file or typed when asked)"
			valid tls_cf_zone '^[0-9a-f]{32}$' "a Cloudflare zone id (32 hexadecimal characters)" \
				"Cloudflare zone id of $tls_domain (its Overview page, API section)"
		fi
		say "HTTPS: certificate for $tls_domain (Let's Encrypt, DNS challenge through Cloudflare)"
		# the token goes through stdin, never on a command line
		printf '%s\n' "$cf" | on_node "$node" pct exec "$ct" -- bash -c \
			"/root/mcp-proxmox-secure-src/pve/setup-tls.sh $tls_domain ${tls_cf_zone:--}" ||
			die "HTTPS setup failed (see above); the server keeps running as it was"
	fi
	if [[ $ha == yes ]]; then
		if ha-manager config | grep -q "^ct:$ct\$"; then
			say "LXC $ct is already in HA"
		else
			ha-manager add "ct:$ct" --state started && say "LXC $ct added to HA"
		fi
	fi
	;;
esac

echo
say "paired: ${paired[*]:-none}"
((${#failed[@]} == 0)) || say "failed: ${failed[*]} (see the messages above; fix and run again)"
base=http://$mcp_ip:8765/mcp
if [[ $server == lxc ]]; then
	served=$(in_guest "$ct" "sed -n 's/^tls_cert = .*# \\([^ ]*\\) (acme.sh)\$/\\1/p' /etc/mcp-proxmox-secure/config.toml" | tr -d '[:space:]')
	[[ -z $served ]] || base=https://$served:8765/mcp
fi
say "server URL: $base"
[[ $node_maint == no ]] || granted+=(node-maintenance)
! has grow-storage || granted+=(grow-storage)
[[ $create_lxc == no ]] || granted+=(create-lxc)
! has pair-guests || granted+=(pair-guests)
! has node-commands || granted+=(node-commands)
say "permissions: $( ((${#granted[@]})) && echo "${granted[*]}" || echo "none (read only)")"
echo "    change them with --guests none --reconfigure permissions, then reconnect your MCP clients"
if [[ -n $client_token ]]; then
	cat <<EOF

Client token for $client_name (shown once, not stored):
  $client_token
Claude Code:
  claude mcp add --transport http proxmox $base --header "Authorization: Bearer $client_token" -s user
Codex (~/.codex/config.toml; put the token in the PROXMOX_MCP_TOKEN environment variable):
  [mcp_servers.proxmox]
  url = "$base"
  bearer_token_env_var = "PROXMOX_MCP_TOKEN"
Any other client: send the header "Authorization: Bearer <token>" to $base
EOF
fi

#!/bin/bash
# Creates the Proxmox VE user, roles and the two API tokens mcp-proxmox-secure uses.
# Run as root on any cluster node. Prints each token secret once: store them in
# the files your config.toml points to (mode 0640). With OUT_DIR set, writes them
# to $OUT_DIR/secrets/ instead.
#
#   read token: everything the read tools need. No Sys.Modify, no console.
#   ops token: guest operations and HA rules and states (Sys.Console on / without propagation),
#               and node shutdown for cluster_shutdown (Sys.PowerMgmt on /nodes, role MCPPower);
#               run again to update roles and ACLs; existing tokens are kept.
set -euo pipefail
expire_days=${EXPIRE_DAYS:-180}
expire=$(($(date +%s) + expire_days * 86400))

role() { pveum role add "$1" -privs "$2" 2>/dev/null || pveum role modify "$1" -privs "$2"; }
role MCPRead "Sys.Audit,Sys.Syslog,VM.Audit,VM.GuestAgent.Audit,Datastore.Audit,Pool.Audit,SDN.Audit"
role MCPHARules "Sys.Console"
role MCPPower "Sys.PowerMgmt"
role MCPOps "VM.PowerMgmt,VM.Snapshot,VM.Snapshot.Rollback,VM.Config.CPU,VM.Config.Memory,VM.Config.Disk,VM.Config.Network,VM.Config.Options,VM.Config.HWType,VM.Config.CDROM,VM.Config.Cloudinit,VM.Replicate"

pveum user add mcp@pve --comment "mcp-proxmox-secure (API tokens only, no password)" 2>/dev/null || true
pveum acl modify / -user mcp@pve -role MCPRead
pveum acl modify /vms -user mcp@pve -role MCPRead,MCPOps
# the ops token is privilege-separated: Sys.Console must be on the user too for cluster_ha_rule_set
pveum acl modify / -user mcp@pve -role MCPHARules -propagate 0
# a role on a deeper path replaces the inherited ones, so /nodes must repeat MCPRead or node reads get 403
pveum acl modify /nodes -user mcp@pve -role MCPRead,MCPPower

for t in read ops; do
	if pveum user token list mcp@pve --output-format json | grep -q "\"tokenid\":\"$t\""; then
		echo "token mcp@pve!$t exists, kept (remove it first to rotate it)" >&2
		continue
	fi
	echo "== mcp@pve!$t (expires in $expire_days days)"
	if [[ -n ${OUT_DIR:-} ]]; then # used by install.sh: write the secret to a file instead of printing it
		pveum user token add mcp@pve "$t" --privsep 1 --expire "$expire" --comment "mcp-proxmox-secure $t" \
			--output-format json | perl -MJSON::PP -0777 -ne 'print "mcp\@pve!'"$t"'=", decode_json($_)->{value}, "\n"' \
			>"$OUT_DIR/secrets/pve-$t-token"
		chmod 0640 "$OUT_DIR/secrets/pve-$t-token"
	else
		pveum user token add mcp@pve "$t" --privsep 1 --expire "$expire" --comment "mcp-proxmox-secure $t"
	fi
done
pveum acl modify / -token 'mcp@pve!read' -role MCPRead
pveum acl modify /vms -token 'mcp@pve!ops' -role MCPOps
pveum acl modify / -token 'mcp@pve!ops' -role MCPHARules -propagate 0
# cluster_shutdown only: shut down or reboot nodes. Remove both MCPPower ACLs to take it away.
pveum acl modify /nodes -token 'mcp@pve!ops' -role MCPPower
# storage_content: Proxmox lists guest disks only with Datastore.Audit on the storage and VM.Config.Disk on the guest
pveum acl modify /storage -token 'mcp@pve!ops' -role MCPRead
echo "Token file format: mcp@pve!read=<secret> (one line)"

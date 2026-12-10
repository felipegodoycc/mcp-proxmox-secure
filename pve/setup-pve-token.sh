#!/bin/bash
# Creates the Proxmox VE user, roles and the two API tokens mcp-proxmox-secure uses.
# Run as root on any cluster node. Prints each token secret once: store them in
# the files your config.toml points to (mode 0600).
#
#   read token: everything the read tools need. No Sys.Modify, no console.
#   ops token:  power and snapshots on guests only (approved actions, start, snapshot).
set -euo pipefail
expire_days=${EXPIRE_DAYS:-180}
expire=$(($(date +%s) + expire_days * 86400))

role() { pveum role add "$1" -privs "$2" 2>/dev/null || pveum role modify "$1" -privs "$2"; }
role MCPRead "Sys.Audit,Sys.Syslog,VM.Audit,VM.GuestAgent.Audit,Datastore.Audit,Pool.Audit,SDN.Audit"
role MCPOps "VM.PowerMgmt,VM.Snapshot,VM.Snapshot.Rollback"

pveum user add mcp@pve --comment "mcp-proxmox-secure (API tokens only, no password)" 2>/dev/null || true
pveum acl modify / -user mcp@pve -role MCPRead
pveum acl modify /vms -user mcp@pve -role MCPOps

for t in read ops; do
	if pveum user token list mcp@pve --output-format json | grep -q "\"tokenid\":\"$t\""; then
		echo "token mcp@pve!$t already exists; remove it first to rotate it" >&2
		continue
	fi
	echo "== mcp@pve!$t (expires in $expire_days days)"
	pveum user token add mcp@pve "$t" --privsep 1 --expire "$expire" --comment "mcp-proxmox-secure $t"
done
pveum acl modify / -token 'mcp@pve!read' -role MCPRead
pveum acl modify /vms -token 'mcp@pve!ops' -role MCPOps
echo "Token file format: mcp@pve!read=<secret> (one line)"

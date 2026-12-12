#!/bin/bash
# HTTPS for the MCP server, run by pve/install.sh inside its LXC: a Let's Encrypt certificate obtained
# with acme.sh through a Cloudflare DNS challenge. Let's Encrypt only reads a TXT record in public DNS,
# so the server is never exposed to the internet. acme.sh keeps the token to renew by itself (cron)
# and restarts the server after each renewal.
#
#   setup-tls.sh <domain> <cloudflare zone id|->   Cloudflare API token on stdin (not needed once issued)
#   setup-tls.sh none                              back to plain HTTP
set -euo pipefail
domain=$1 zone=${2:--}
config=/etc/mcp-proxmox-secure/config.toml dir=/etc/mcp-proxmox-secure-tls
acme=/root/.acme.sh/acme.sh
ACME_VERSION=3.1.8 # pinned: a moving branch would run whatever it holds today as root
say() { echo "==> $*"; }
export LC_ALL=C.UTF-8 # the LXC template has no other locale: apt and perl warn otherwise

# drop tls_cert/tls_key from [server], commented or not
sed -i '/^#\{0,1\} *tls_\(cert\|key\) = /d' "$config"
if [[ $domain == none ]]; then
	systemctl restart mcp-proxmox-secure
	say "serving plain HTTP again; acme.sh still renews the certificate until you remove it ($acme --remove -d <name> --ecc)"
	exit 0
fi

if [[ ! -x $acme ]]; then
	if ! command -v crontab >/dev/null || ! command -v curl >/dev/null || ! command -v openssl >/dev/null; then
		apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq cron curl openssl ca-certificates >/dev/null
	fi
	tmp=$(mktemp -d)
	curl -fsSL "https://github.com/acmesh-official/acme.sh/archive/refs/tags/v$ACME_VERSION.tar.gz" | tar -xz -C "$tmp"
	(cd "$tmp/acme.sh-$ACME_VERSION" && ./acme.sh --install --home /root/.acme.sh >/dev/null)
	rm -rf "$tmp"
fi

if [[ ! -s /root/.acme.sh/${domain}_ecc/fullchain.cer ]]; then
	read -r CF_Token || true
	[[ -n ${CF_Token:-} && $zone != - ]] || { echo "a Cloudflare API token and zone id are needed for the first certificate" >&2; exit 2; }
	export CF_Token CF_Zone_ID=$zone
	"$acme" --issue --server letsencrypt --dns dns_cf -d "$domain" --keylength ec-384
fi

install -d -m 0750 -o root -g mcp-proxmox-secure "$dir"
fix="chgrp mcp-proxmox-secure $dir/cert.pem $dir/key.pem && chmod 0640 $dir/cert.pem $dir/key.pem"
"$acme" --install-cert -d "$domain" --ecc --fullchain-file "$dir/cert.pem" --key-file "$dir/key.pem" \
	--reloadcmd "$fix && systemctl try-restart mcp-proxmox-secure" >/dev/null
eval "$fix"
sed -i "/^port = /a tls_cert = \"$dir/cert.pem\"  # $domain (acme.sh)\ntls_key = \"$dir/key.pem\"" "$config"
systemctl restart mcp-proxmox-secure
sleep 3
# without a token the server must answer 401: proves TLS, the certificate's name and that it is up
code=$(curl -sS -o /dev/null -w '%{http_code}' --resolve "$domain:8765:127.0.0.1" "https://$domain:8765/mcp" || true)
if [[ $code == 401 ]]; then
	say "HTTPS works: https://$domain:8765/mcp (certificate renewed automatically by acme.sh)"
else
	say "WARNING: https://$domain:8765/mcp answered '$code' instead of 401: journalctl -u mcp-proxmox-secure -n 50"
fi

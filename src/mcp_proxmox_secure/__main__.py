"""Command line: run the server, or create a client token."""

from __future__ import annotations

import argparse
import logging
import secrets
import sys

from . import __version__


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mcp-proxmox-secure", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="run the MCP server (Streamable HTTP at /mcp)")
    serve.add_argument("-c", "--config", default="/etc/mcp-proxmox-secure/config.toml")
    tok = sub.add_parser("new-client-token", help="print a new bearer token and the line for [clients]")
    tok.add_argument("name")
    args = parser.parse_args(argv)

    if args.cmd == "new-client-token":
        from .server import token_digest

        token = secrets.token_urlsafe(32)
        print(f"token for {args.name} (give it to the client, it is not stored):\n  {token}")
        print(f'line for [clients] in config.toml:\n  {args.name} = "{token_digest(token)}"')
        return 0

    import uvicorn

    from . import config
    from .approvals import Store, Telegram
    from .ha import HA
    from .pve import PVE
    from .server import Audit, Ops, app
    from .ssh import SSH

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = config.load(args.config)
    ops = Ops(
        cfg,
        PVE(cfg.pve_urls, cfg.pve_read_token, cfg.pve_ops_token, cfg.pve_verify),
        SSH(
            cfg.ssh_read_key,
            cfg.ssh_ops_key,
            cfg.ssh_known_hosts,
            cfg.ssh_timeout,
            cfg.ssh_node_key,
            cfg.create.ssh_key if cfg.create else cfg.ssh_pair_key,
            cfg.ssh_shell_key,
        ),
        Store(cfg.state_db),
        Telegram(cfg.telegram_bot_token, cfg.telegram_chat_id, cfg.telegram_approvers),
        Audit(cfg.audit_log),
        HA(cfg.ha_url, cfg.ha_token, cfg.ha_verify) if cfg.ha_url and cfg.ha_token else None,
    )
    uvicorn.run(
        app(ops),
        host=cfg.listen_host,
        port=cfg.listen_port,
        ssl_certfile=cfg.tls_cert,
        ssl_keyfile=cfg.tls_key,
        proxy_headers=False,
        server_header=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

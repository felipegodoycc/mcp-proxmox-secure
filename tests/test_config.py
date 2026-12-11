from pathlib import Path

import pytest

from mcp_proxmox_secure import config

EXAMPLE = Path(__file__).parent.parent / "config.example.toml"


def test_example_config_loads(tmp_path: Path) -> None:
    text = EXAMPLE.read_text().replace("/etc/mcp-proxmox-secure/secrets", str(tmp_path))
    text = text.replace('# claude-code = "<sha256 hex>"', f'claude-code = "{"a" * 64}"')
    for name in ("pve-read-token", "pve-ops-token", "telegram-bot-token"):
        (tmp_path / name).write_text("secret\n")
    path = tmp_path / "config.toml"
    path.write_text(text)
    cfg = config.load(path)
    assert cfg.guests[102].snapshot_before_changes is False
    assert cfg.pve_read_token == "secret"
    assert cfg.telegram_approvers == frozenset({123456789})
    assert cfg.nodes == {} and cfg.ssh_node_key is None  # node maintenance is off unless configured

    for line in ("# [nodes]", "# ssh_key", "# [nodes.hosts]", "# node1"):
        text = text.replace(line, line[2:])
    path.write_text(text)
    cfg = config.load(path)
    assert cfg.nodes == {"node1": "192.0.2.10"} and cfg.ssh_node_key == "/etc/mcp-proxmox-secure/ssh/mcp-node"
    assert cfg.ha_url is None and cfg.ha_token is None  # Home Assistant is off unless configured

    for line in ("# [homeassistant]", "# url", "# token_file", "# vmid"):
        text = text.replace(line, line[2:])
    (tmp_path / "homeassistant-token").write_text("ha-secret\n")
    path.write_text(text)
    cfg = config.load(path)
    assert (cfg.ha_url, cfg.ha_token, cfg.ha_vmid) == ("http://192.0.2.30:8123", "ha-secret", 101)


def test_clients_are_required(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(EXAMPLE.read_text())
    with pytest.raises(ValueError, match="clients"):
        config.load(path)

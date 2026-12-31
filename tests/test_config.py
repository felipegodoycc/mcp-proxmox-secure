from pathlib import Path

import pytest

from mcp_proxmox_secure import config

EXAMPLE = Path(__file__).parent.parent / "config.example.toml"


def uncomment(text: str, section: str) -> str:
    """Turn on one optional section of the example: from its header to the next blank line."""
    before, block = text.split(f"# [{section}]", 1)
    block, after = block.split("\n\n", 1)
    return f"{before}[{section}]{block.replace(chr(10) + '# ', chr(10))}\n\n{after}"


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

    assert cfg.permissions == config.PERMISSIONS  # an installation from before the choice keeps everything
    assert cfg.create is None  # and so is LXC creation

    text = uncomment(text, "nodes")
    path.write_text(text)
    cfg = config.load(path)
    assert cfg.nodes == {"node1": "192.0.2.10"} and cfg.ssh_node_key == "/etc/mcp-proxmox-secure/ssh/mcp-node"
    assert cfg.ha_url is None and cfg.ha_token is None  # Home Assistant is off unless configured

    path.write_text(uncomment(text, "create"))
    create = config.load(path).create
    assert create is not None and create.storage == "local-zfs" and create.hosts == {"node1": "192.0.2.10"}
    assert cfg.grow_hosts == {}  # growing storage too
    path.write_text(uncomment(text, "grow"))
    grow = config.load(path)
    assert grow.grow_hosts == {"node1": "192.0.2.10"} and grow.ssh_node_key == "/etc/mcp-proxmox-secure/ssh/mcp-node"
    assert cfg.pair_hosts == {} and cfg.ssh_pair_key is None  # pairing existing containers too
    path.write_text(uncomment(text, "pair"))
    assert config.load(path).pair_hosts == {"node1": "192.0.2.10"}
    assert cfg.shell_hosts == {} and cfg.ssh_shell_key is None  # and commands on the nodes
    path.write_text(uncomment(text, "shell"))
    assert config.load(path).shell_hosts == {"node1": "192.0.2.10"}

    text = uncomment(text, "homeassistant")
    (tmp_path / "homeassistant-token").write_text("ha-secret\n")
    path.write_text(text)
    cfg = config.load(path)
    assert (cfg.ha_url, cfg.ha_token, cfg.ha_vmid) == ("http://192.0.2.30:8123", "ha-secret", 101)


def test_permissions_can_be_narrowed_but_not_invented(tmp_path: Path) -> None:
    text = EXAMPLE.read_text().replace("/etc/mcp-proxmox-secure/secrets", str(tmp_path))
    text = text.replace('# claude-code = "<sha256 hex>"', f'claude-code = "{"a" * 64}"')
    for name in ("pve-read-token", "pve-ops-token", "telegram-bot-token"):
        (tmp_path / name).write_text("secret\n")
    path = tmp_path / "config.toml"
    for granted, want in (("[]", frozenset()), ('["power"]', frozenset({"power"}))):
        path.write_text(f"{text}\n[permissions]\ngranted = {granted}\n")
        assert config.load(path).permissions == want
    path.write_text(f'{text}\n[permissions]\ngranted = ["root"]\n')
    with pytest.raises(ValueError, match="unknown root"):
        config.load(path)


def test_clients_are_required(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(EXAMPLE.read_text())
    with pytest.raises(ValueError, match="clients"):
        config.load(path)

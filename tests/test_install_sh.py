"""Runs pve/install.sh --server none against stubbed Proxmox commands (pvesh, pveum, pct, qm, ssh)."""

import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

STUBS = {
    "hostname": "echo nodo1",
    "pvesh": r"""
case "$2" in
/cluster/status) echo '[{"type":"cluster","name":"c"},
  {"type":"node","name":"nodo1","ip":"192.0.2.51"},{"type":"node","name":"nodo2","ip":"192.0.2.50"}]' ;;
/cluster/resources) echo '[{"vmid":105,"type":"qemu","node":"nodo2","status":"running","name":"vm5"},
  {"vmid":103,"type":"lxc","node":"nodo1","status":"running","name":"ct3"},
  {"vmid":104,"type":"lxc","node":"nodo1","status":"stopped","name":"ct4"},
  {"vmid":9000,"type":"qemu","node":"nodo1","status":"stopped","name":"tpl","template":1}]' ;;
esac""",
    "pveum": r"""
echo "pveum $*" >>"$LOG"
case "$*" in
*"token list"*) echo '[]' ;;
*"token add"*) echo '{"value":"secret-'"$5"'"}' ;;
esac""",
    # Fake guest: answers the few scripts install.sh sends.
    "guest": r"""
script=$1; echo "guest $VMID: ${script:0:40}" >>"$LOG"
case "$script" in
*"ip -o route get"*) echo "192.0.2.$VMID" ;;
*ssh_host_ed25519_key.pub*) echo "ssh-ed25519 AAAAkey$VMID root@g" ;;
*install-guest.sh*) [[ $script == *--ops-key* ]] && echo "ops $VMID" >>"$LOG"; : ;;
esac""",
    "pct": 'shift; VMID=$1 exec guest "$5"',  # pct exec <vmid> -- bash -c <script>
    "qm": r"""
out=$(VMID=$3 guest "${9}")  # qm guest exec <vmid> --timeout 600 -- bash -c <script>
perl -MJSON::PP -e 'print encode_json({exitcode=>0, "out-data"=>$ARGV[0]})' "$out"
""",
    # nodo2 over the cluster SSH: run the quoted command locally
    "ssh": 'shift 4; echo "ssh $*" >>"$LOG"; eval "$*"',
    "whiptail": "exit 1",
}


@pytest.fixture
def env(tmp_path):
    if not shutil.which("perl") or not shutil.which("ssh-keygen"):
        pytest.skip("needs perl and ssh-keygen")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name, body in STUBS.items():
        (bin_ / name).write_text("#!/bin/bash\n" + body + "\n")
        (bin_ / name).chmod(0o755)
    ca = tmp_path / "ca.pem"
    ca.write_text("CA\n")
    return {
        **os.environ,
        "PATH": f"{bin_}:{os.environ['PATH']}",
        "MCP_INSTALL_TEST": "1",
        "PVE_ROOT_CA": str(ca),
        "LOG": str(tmp_path / "log"),
    }


def run(env, out, *args):
    cmd = [str(REPO / "pve/install.sh"), "--server", "none", "--mcp-ip", "192.0.2.70", "--out", str(out), "--yes"]
    return subprocess.run([*cmd, *args], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)


def test_pairs_lxc_and_vm(env, tmp_path):
    out = tmp_path / "cfg"
    r = run(env, out, "--guests", "103,105", "--ops-guests", "105")
    assert r.returncode == 0, r.stderr
    cfg = tomllib.loads((out / "config.toml").read_text())
    assert cfg["pve"]["url"] == "https://192.0.2.51:8006"
    assert cfg["guests"] == {"103": {"host": "192.0.2.103"}, "105": {"host": "192.0.2.105"}}
    assert (out / "secrets/pve-read-token").read_text() == "mcp@pve!read=secret-read\n"
    assert (out / "ssh/known_hosts").read_text().splitlines() == [
        "192.0.2.103 ssh-ed25519 AAAAkey103",
        "192.0.2.105 ssh-ed25519 AAAAkey105",
    ]
    log = Path(env["LOG"]).read_text()
    assert "ssh pct" not in log and "ssh qm guest exec 105" in log  # VM on nodo2 reached over SSH
    assert "ops 105" in log and "ops 103" not in log
    assert oct((out / "config.toml").stat().st_mode & 0o777) == "0o600"

    # second run adds a guest, keeps the earlier ones, reuses tokens and keys
    key = (out / "ssh/mcp-read").read_text()
    r = run(env, out, "--guests", "103", "--ops-guests", "none")
    assert r.returncode == 0, r.stderr
    assert set(tomllib.loads((out / "config.toml").read_text())["guests"]) == {"103", "105"}
    assert (out / "ssh/mcp-read").read_text() == key
    assert Path(env["LOG"]).read_text().count("token add") == 2


@pytest.mark.parametrize(
    ("guests", "error"),
    [("104", "not running"), ("999", "does not exist"), (None, "no terminal")],
)
def test_rejects_bad_choices(env, tmp_path, guests, error):
    args = ["--ops-guests", "none"] + (["--guests", guests] if guests else [])
    r = run(env, tmp_path / "cfg", *args)
    assert r.returncode != 0 and error in r.stderr

"""Runs pve/mcp-create-ops against stubbed Proxmox commands."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "pve" / "mcp-create-ops"

STUBS = {
    "hostname": "echo node1",
    "pvesh": r"""
case "$*" in
"get /pools --poolid mcp-created --output-format json")
  echo '[{"members":[{"vmid":100,"type":"lxc","node":"node1"},
    {"vmid":101,"type":"lxc","node":"node2"},{"vmid":102,"type":"qemu","node":"node1"}]}]' ;;
"get /nodes/node1/lxc/"*"/config --output-format json")
  printf '{"unprivileged":%s,"features":"%s"}\n' "${UNPRIVILEGED:-1}" "$FEATURES" ;;
*) exit 1 ;;
esac""",
    "pct": r"""
echo "pct $*" >>"$LOG"
case "$1 $2" in
"status 100" | "status 103") echo "status: $STATUS" ;;
"set 100") : ;;
"exec 100" | "exec 103")
  case "$6" in
  "ip -o route get 192.0.2.1 "*)
    [[ -z $DELAY || -f $STATE/slept ]] && echo "${CT_IP:-192.0.2.10}" ;;
  *"/etc/os-release"*) [[ -z $UNSUPPORTED ]] ;;
  *"tar -xz"*) tar -tzf - >/dev/null ;;
  "/root/mcp-guest/install-guest.sh "*) echo "installing"; [[ -z $INSTALL_FAILS ]] ;;
  "cat /etc/ssh/ssh_host_ed25519_key.pub") echo "ssh-ed25519 HOSTKEY guest" ;;
  *) exit 1 ;;
  esac ;;
*) exit 1 ;;
esac""",
    "sleep": 'echo "sleep $*" >>"$LOG"; touch "$STATE/slept"',
}


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    bin_dir, lib = tmp_path / "bin", tmp_path / "lib"
    bin_dir.mkdir()
    lib.mkdir()
    for name, body in STUBS.items():
        (bin_dir / name).write_text("#!/bin/bash\n" + body + "\n")
        (bin_dir / name).chmod(0o755)
    for name in ("install-guest.sh", "mcp-guest-read", "mcp-guest-ops"):
        (lib / name).touch()
    (lib / "from").write_text("192.0.2.1\n")
    (lib / "mcp-read.pub").write_text("ssh-ed25519 READKEY\n")
    (lib / "mcp-ops.pub").write_text("ssh-ed25519 OPSKEY\n")
    return {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STATE": str(tmp_path),
        "LOG": str(tmp_path / "calls.log"),
        "MCP_CREATE_LIB": str(lib),
        "MCP_CREATE_NET_TRIES": "3",
        "STATUS": "running",
    }


def run(env: dict[str, str], *granted: str, ssh: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *granted], env=dict(env, SSH_ORIGINAL_COMMAND=ssh), capture_output=True, text=True
    )


def calls(env: dict[str, str]) -> str:
    return Path(env["LOG"]).read_text() if Path(env["LOG"]).exists() else ""


def test_ssh_refuses_invalid_requests(env) -> None:
    refused = (
        "start 100",
        "keyctl 100 extra",
        "pair 100 read extra",
        "keyctl 100;id",
        "pair 100 ops|id",
        "pair 100 admin",
    )
    for cmd in refused:
        r = run(env, ssh=cmd)
        assert r.returncode == 2 and "pool" not in r.stderr, cmd
    for vmid in ("99", "0100", "1000000000", "-100", "100x", "$(id)"):
        r = run(env, ssh=f"pair {vmid} read")
        assert r.returncode == 2 and "invalid VMID" in r.stderr, vmid
    assert "pct" not in calls(env)


@pytest.mark.parametrize("vmid", [103, 101, 102], ids=["outside-pool", "other-node", "qemu"])
def test_refuses_guests_outside_scope(env, vmid) -> None:
    r = run(env, ssh=f"pair {vmid} read")
    assert r.returncode == 2 and "pool mcp-created" in r.stderr
    assert "pct" not in calls(env)


def test_pair_permission_reaches_containers_outside_the_pool(env) -> None:
    for granted in (["pair"], ["create", "pair"]):
        r = run(env, *granted, ssh="pair 103 read")
        assert r.returncode == 0 and "paired 192.0.2.10" in r.stdout, r.stderr
        r = run(env, *granted, ssh="keyctl 103")  # only pairing, never other changes
        assert r.returncode == 2
        assert run(env, *granted, ssh="").returncode == 2  # the granted words are never taken as a request
    assert run(env, "create", ssh="pair 103 read").returncode == 2
    assert "create-lxc permission is off" in run(env, "pair", ssh="keyctl 100").stderr
    assert "pct set" not in calls(env)
    r = run(dict(env, UNPRIVILEGED="0"), "pair", ssh="pair 103 read")
    assert r.returncode == 2 and "is privileged" in r.stderr


def test_pair_refuses_the_mcp_server_itself(env) -> None:
    env["CT_IP"] = "192.0.2.1"
    r = run(env, "pair", ssh="pair 103 ops")
    assert r.returncode == 2 and "MCP server itself" in r.stderr
    assert "install-guest.sh" not in calls(env)


def test_refuses_privileged_container(env) -> None:
    env["UNPRIVILEGED"] = "0"
    r = run(env, ssh="keyctl 100")
    assert r.returncode == 2 and "is privileged" in r.stderr
    assert "pct" not in calls(env)


def test_keyctl_requires_stopped(env) -> None:
    r = run(env, ssh="keyctl 100")
    assert r.returncode == 2 and "must be stopped" in r.stderr
    assert "pct set" not in calls(env)


def test_keyctl_preserves_other_features(env) -> None:
    env.update(STATUS="stopped", FEATURES="nesting=1,keyctl=0,fuse=1")
    r = run(env, ssh="keyctl 100")
    assert r.returncode == 0, r.stderr
    assert "pct set 100 --features nesting=1,fuse=1,keyctl=1" in calls(env).splitlines()


def test_pair_requires_running(env) -> None:
    env["STATUS"] = "stopped"
    r = run(env, ssh="pair 100 read")
    assert r.returncode == 2 and "must be running" in r.stderr
    assert "pct exec" not in calls(env)


def test_pair_refuses_unsupported_os(env) -> None:
    env["UNSUPPORTED"] = "1"
    r = run(env, ssh="pair 100 read")
    assert r.returncode == 2 and "unsupported OS" in r.stderr
    assert "install-guest.sh" not in calls(env)


@pytest.mark.parametrize("access", ["read", "ops"])
def test_pair_waits_for_network_and_installs_requested_keys(env, access) -> None:
    env["DELAY"] = "1"
    r = run(env, ssh=f"pair 100 {access}")
    assert r.returncode == 0, r.stderr
    log = calls(env)
    assert log.index("ip -o route") < log.index("sleep 2") < log.rindex("ip -o route") < log.index("/etc/os-release")
    install = next(line for line in log.splitlines() if "install-guest.sh" in line)
    assert "--from 192.0.2.1 --read-key 'ssh-ed25519 READKEY'" in install
    if access == "ops":
        assert "--ops-key 'ssh-ed25519 OPSKEY'" in install
    else:
        assert "--ops-key" not in log and "OPSKEY" not in log
    assert r.stdout.splitlines()[-1] == "paired 192.0.2.10 ssh-ed25519 HOSTKEY"


def test_pair_ops_needs_the_ops_key_on_the_node(env) -> None:
    (Path(env["MCP_CREATE_LIB"]) / "mcp-ops.pub").unlink()  # installed without the commands permission
    r = run(env, ssh="pair 100 ops")
    assert r.returncode == 2 and "commands permission is off" in r.stderr
    assert "install-guest.sh" not in calls(env)
    assert run(env, ssh="pair 100 read").returncode == 0


def test_pair_reports_install_failure(env) -> None:
    env["INSTALL_FAILS"] = "1"
    r = run(env, ssh="pair 100 ops")
    assert r.returncode != 0 and "install-guest.sh failed" in r.stderr
    assert "paired " not in r.stdout

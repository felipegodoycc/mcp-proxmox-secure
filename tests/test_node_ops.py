"""Runs pve/mcp-node-ops against stubbed Proxmox and system commands."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "pve" / "mcp-node-ops"

STUBS = {
    "hostname": "echo nodo1",
    "uname": "echo 6.14.8-2-pve",
    "pvesh": r"""
case "$2" in
/cluster/status) [[ -f $STATE/offline ]] && on=0 || on=1
  echo '[{"type":"cluster","quorate":1},{"type":"node","name":"nodo1","online":1},
    {"type":"node","name":"nodo2","online":'$on'}]' ;;
/cluster/ha/status/current) [[ -f $STATE/stuck ]] && s=started || s=stopped
  echo '[{"type":"service","sid":"ct:100","node":"nodo1","state":"started"},
    {"type":"service","sid":"ct:107","node":"nodo1","state":"'$s'"},
    {"type":"service","sid":"vm:101","node":"nodo2","state":"started"}]' ;;
esac""",
    "ha-manager": r"""
echo "ha-manager $*" >>"$LOG"
[[ $1 == status ]] && echo "lrm nodo1 ($([[ -f $STATE/maint ]] && echo 'maintenance mode' || echo active), now)"
:""",
    "systemd-run": 'echo "systemd-run $*" >>"$LOG"',
    "systemctl": 'echo "systemctl $*" >>"$LOG"',
    "apt-get": 'echo "apt-get $*" >>"$LOG"; [[ ! -f $STATE/apt-fails ]]',
    "sleep": ":",
}


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    bin_dir, state = tmp_path / "bin", tmp_path / "state"
    bin_dir.mkdir()
    state.mkdir()
    for name, body in STUBS.items():
        (bin_dir / name).write_text("#!/bin/bash\n" + body + "\n")
        (bin_dir / name).chmod(0o755)
    (tmp_path / "modules" / "6.14.8-2-pve").mkdir(parents=True)
    return {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STATE": str(state),
        "LOG": str(tmp_path / "calls.log"),
        "MCP_NODE_STATE_DIR": str(tmp_path / "var"),
        "MCP_NODE_LOG": str(tmp_path / "maintenance.log"),
        "MCP_NODE_MODULES": str(tmp_path / "modules"),
        "MCP_NODE_DRAIN_TIMEOUT": "30",
    }


def run(env: dict[str, str], *args: str, ssh: str | None = None) -> subprocess.CompletedProcess[str]:
    e = dict(env, **({"SSH_ORIGINAL_COMMAND": ssh} if ssh is not None else {}))
    return subprocess.run(["bash", str(SCRIPT), *args], env=e, capture_output=True, text=True)


def calls(env: dict[str, str]) -> str:
    return Path(env["LOG"]).read_text() if Path(env["LOG"]).exists() else ""


def state(env: dict[str, str]) -> str:
    return (Path(env["MCP_NODE_STATE_DIR"]) / "state").read_text().split()[0]


def test_ssh_allows_only_status_and_start(env) -> None:
    refused = ("_cycle yes", "_resume", "bash -c id", "status; id", "start yes ct:1;id")
    refused += ("start maybe", "start yes ../x")
    for cmd in refused:
        r = run(env, ssh=cmd)
        assert r.returncode == 2, cmd
    assert "systemd-run" not in calls(env)
    r = run(env, ssh="status")
    assert r.returncode == 0 and "maintenance mode: off" in r.stdout


def test_start_refuses_an_unhealthy_cluster(env) -> None:
    Path(env["STATE"], "offline").touch()
    r = run(env, ssh="start yes")
    assert r.returncode == 2 and "nodo2 offline" in r.stderr
    Path(env["STATE"], "offline").unlink()
    Path(env["STATE"], "maint").touch()
    assert run(env, ssh="start yes").returncode == 2
    assert "systemd-run" not in calls(env)


def test_start_launches_one_cycle_in_the_background(env) -> None:
    r = run(env, ssh="start yes ct:100")
    assert r.returncode == 0, r.stderr
    assert "--unit=mcp-node-maintenance" in calls(env) and "_cycle yes ct:100" in calls(env)
    assert state(env) == "running"
    assert run(env, ssh="start yes").returncode == 2  # one at a time


def test_cycle_upgrades_reboots_and_resumes(env) -> None:
    (Path(env["MCP_NODE_MODULES"]) / "6.14.11-1-pve").mkdir()  # newer kernel arrives with the upgrade
    run(env, "_cycle", "yes", "ct:100")
    log = calls(env)
    assert log.index("node-maintenance enable nodo1") < log.index("dist-upgrade") < log.index("systemctl reboot")
    assert "node-maintenance disable" not in log and state(env) == "rebooting"
    run(env, "_resume")
    assert "node-maintenance disable nodo1" in calls(env) and state(env) == "completed"


def test_cycle_without_reboot_leaves_maintenance(env) -> None:
    run(env, "_cycle", "no", "ct:100")
    assert "systemctl reboot" not in calls(env) and "node-maintenance disable nodo1" in calls(env)
    assert state(env) == "completed"


def test_cycle_stops_when_services_do_not_leave(env) -> None:
    Path(env["STATE"], "stuck").touch()
    run(env, "_cycle", "yes", "ct:100")
    assert "apt-get" not in calls(env) and "node-maintenance disable nodo1" in calls(env)
    assert state(env) == "failed" and "ct:107" in Path(env["MCP_NODE_LOG"]).read_text()


def test_pinned_service_must_be_allowed_to_stay(env) -> None:
    run(env, "_cycle", "yes")  # ct:100 is pinned to this node and not allowed
    assert state(env) == "failed" and "apt-get" not in calls(env)

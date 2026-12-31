"""Runs pve/install.sh against stubbed Proxmox commands (pvesh, pveum, pct, qm, ssh, pveam, pvesr, ha-manager)."""

import json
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
  {"vmid":9000,"type":"qemu","node":"nodo1","status":"stopped","name":"tpl","template":1}'
  # the MCP's LXC, once created on nodo2's side of the test (to exercise SSH to another node)
  [[ -f $STATE/ct110 ]] &&
    echo ',{"vmid":110,"type":"lxc","node":"nodo2","status":"running","name":"mcp-proxmox-secure"}'
  echo ']' ;;
/cluster/nextid) echo 110 ;;
/nodes/nodo1/storage) echo '[{"storage":"local","type":"dir","active":1},{"storage":"tank","type":"zfspool","active":1},
  {"storage":"nfs","type":"nfs","active":0}]' ;;
/nodes/nodo1/network) echo '[{"iface":"vmbr1"},{"iface":"vmbr0"}]' ;;
esac""",
    "pveum": r"""
echo "pveum $*" >>"$LOG"
case "$*" in
"acl list"*) cat "$STATE/acl.json" 2>/dev/null || echo '[]' ;;
*"token list"*) printf '['
  for t in read ops; do [[ -f $STATE/tok-$t ]] && printf '{"tokenid":"%s"},' "$t"; done
  echo '{}]' ;;
*"token add"*) touch "$STATE/tok-$5"; echo '{"value":"secret-'"$5"'"}' ;;
*"token remove"*) rm -f "$STATE/tok-$5" ;;
esac""",
    # Fake guest: answers the few scripts install.sh sends.
    "guest": r"""
script=$1; echo "guest $VMID: ${script:0:40}" >>"$LOG"
case "$script" in
*"ip -o route get"*) [[ $VMID == 110 ]] && echo 192.0.2.70 || echo "192.0.2.$VMID" ;;
"test -f /etc/mcp-proxmox-secure/config.toml") [[ -f $STATE/ct-config.tgz ]] ;;
*"tar -xz -C /etc/mcp-proxmox-secure.new"*) cat >"$STATE/ct-config.tgz" ;;
*"tar -xz -C /root/mcp-proxmox-secure-src"*) cat >/dev/null; [[ ! -f $STATE/fail-push ]] ;;
*setup-tls.sh*) echo "tls ${script#*setup-tls.sh } $(cat)" >>"$LOG" ;;
*_ecc/fullchain.cer*) [[ -f $STATE/cert ]] ;;
*ssh_host_ed25519_key.pub*) echo "ssh-ed25519 AAAAkey$VMID root@g" ;;
*install-guest.sh*) echo "pair $VMID ${script#*install-guest.sh }" >>"$LOG"
  [[ $script == *--ops-key* ]] && echo "ops $VMID" >>"$LOG"; : ;;
esac""",
    "pct": r"""
case $1 in
create) echo "pct $*" >>"$LOG"; touch "$STATE/ct$2" ;;
status) [[ $2 != 110 || -f $STATE/ct$2-running ]] && echo "status: running" || echo "status: stopped" ;;
start) echo "pct $*" >>"$LOG"; touch "$STATE/ct$2-running" ;;
exec) # pct exec <vmid> -- bash -c <script> | pct exec <vmid> -- tar ... (reads the LXC's config)
  if [[ $4 == bash ]]; then VMID=$2 exec guest "$6"; else cat "$STATE/ct-config.tgz"; fi ;;
esac""",
    "qm": r"""
case $1 in
guest) if [[ $2 == cmd ]]; then [[ -f $STATE/no-agent-$3 ]] && exit 2; exit 0; fi ;;
set) echo "qm $*" >>"$LOG"; exit 0 ;;
reboot) echo "qm $*" >>"$LOG"; rm -f "$STATE/no-agent-$2"; exit 0 ;;
esac
out=$(VMID=$3 guest "${9}")  # qm guest exec <vmid> --timeout 600 -- bash -c <script>
perl -MJSON::PP -e 'print encode_json({exitcode=>0, "out-data"=>$ARGV[0]})' "$out"
""",
    # nodo2 over the cluster SSH: run the quoted command locally
    "ssh": r"""echo "$*" >>"$STATE/ssh-args"
if [[ -f $STATE/no-ssh ]]; then echo "Host key verification failed." >&2; exit 255; fi
while [[ $1 != -- ]]; do shift; done
shift; echo "ssh $*" >>"$LOG"
eval "$*"
""",
    "whiptail": "exit 1",
    "pveam": r"""echo "pveam $*" >>"$LOG"
[[ $1 == available ]] && echo "system debian-13-standard_13.1-2_amd64.tar.zst amd64"; :""",
    "pvesr": r"""echo "pvesr $*" >>"$LOG"; [[ $1 == create-local-job ]] && touch "$STATE/repl"
[[ $1 == list && -f $STATE/repl ]] && echo "110-0 nodo1"; :""",
    "ha-manager": r"""echo "ha $*" >>"$LOG"; [[ $1 == add ]] && touch "$STATE/ha"
[[ $1 == config && -f $STATE/ha ]] && echo "ct:110"; :""",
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
        "STATE": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "MCP_WORK_DIR": str(tmp_path / "pending"),
    }


CMD_NONE = [str(REPO / "pve/install.sh"), "--server", "none", "--mcp-ip", "192.0.2.70", "--yes", "--out"]


def run(env, out, *args):
    cmd = [str(REPO / "pve/install.sh"), "--server", "none", "--mcp-ip", "192.0.2.70", "--out", str(out), "--yes"]
    return subprocess.run([*cmd, *args], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)


def test_pairs_lxc_and_vm(env, tmp_path):
    out = tmp_path / "cfg"
    r = run(env, out, "--guests", "103,105", "--ops-guests", "105")
    assert r.returncode == 0, r.stderr
    cfg = tomllib.loads((out / "config.toml").read_text())
    assert cfg["pve"]["url"] == ["https://192.0.2.51:8006", "https://192.0.2.50:8006"]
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


def ct_config(tmp_path):
    """config.toml as pushed into the MCP's LXC."""
    out = subprocess.run(
        ["tar", "-xzO", "-f", str(tmp_path / "ct-config.tgz"), "mcp-proxmox-secure/config.toml"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return tomllib.loads(out)


def test_server_in_new_lxc_then_rerun_reads_config_from_it(env, tmp_path):
    lxc = [str(REPO / "pve/install.sh"), "--server", "lxc", "--ct", "110", "--yes", "--ha", "yes"]
    new = ["--ct-ip", "192.0.2.70/24", "--ct-gw", "192.0.2.1", "--ct-storage", "tank", "--ct-bridge", "vmbr0"]
    tg = ["--telegram-chat-id", "-100", "--telegram-approver", "42"]
    r = subprocess.run(
        [*lxc, *new, *tg, "--replicate-to", "nodo2", "--guests", "103", "--ops-guests", "103"],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert r.returncode == 0, r.stderr
    log = Path(env["LOG"]).read_text()
    assert "pct create 110 local:vztmpl/debian-13-standard_13.1-2_amd64.tar.zst" in log
    assert "ip=192.0.2.70/24,gw=192.0.2.1" in log
    assert "pair 103 --from 192.0.2.70 " in log
    assert (
        "mcp-proxmox-secure-src/pve/install" in log
        and "pvesr create-local-job 110-0 nodo2" in log
        and "ha add ct:110" in log
    )
    cfg = ct_config(tmp_path)
    assert set(cfg["guests"]) == {"103"} and cfg["telegram"]["chat_id"] == -100
    assert "Bearer " in r.stdout and "http://192.0.2.70:8765/mcp" in r.stdout
    assert not (tmp_path / "pending").exists(), "work copy left on the node"
    assert "pct start 110" in log

    # second run, LXC now on nodo2: config comes back from the LXC, guests accumulate, nothing recreated
    r = subprocess.run(
        [*lxc, "--replicate-to", "nodo1", "--guests", "105", "--ops-guests", "none"],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert r.returncode == 0, r.stderr
    log = Path(env["LOG"]).read_text()
    assert log.count("pct create") == 1 and log.count("token add") == 2 and log.count("ha add") == 1
    assert log.count("create-local-job") == 1
    cfg = ct_config(tmp_path)
    assert set(cfg["guests"]) == {"103", "105"} and cfg["telegram"]["approver_ids"] == [42]
    assert "Bearer " not in r.stdout  # client token kept

    # third run: nothing new to pair, only change the approvers; the server is updated again
    r = subprocess.run(
        [*lxc, "--replicate-to", "nodo1", "--guests", "none", "--telegram-approver", "42, 43"],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert r.returncode == 0, r.stderr
    assert "only updated" in r.stdout
    cfg = ct_config(tmp_path)
    assert set(cfg["guests"]) == {"103", "105"} and cfg["telegram"]["approver_ids"] == [42, 43]
    assert Path(env["LOG"]).read_text().count("guest 110: /root/mcp-proxmox-secure-src/pve/install") == 3


def test_lxc_cannot_pair_itself(env, tmp_path):
    (tmp_path / "ct110").touch()
    r = subprocess.run(
        [
            str(REPO / "pve/install.sh"),
            "--server",
            "lxc",
            "--ct",
            "110",
            "--yes",
            "--ha",
            "no",
            "--replicate-to",
            "none",
            "--guests",
            "110",
            "--ops-guests",
            "none",
        ],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert r.returncode != 0 and "own LXC" in r.stderr


def test_add_guests_reuses_running_lxc_and_keeps_existing_guests(env, tmp_path):
    cfg = tmp_path / "mcp-proxmox-secure"
    first = run(env, cfg, "--guests", "103", "--ops-guests", "103")
    assert first.returncode == 0, first.stderr
    subprocess.run(["tar", "-czf", str(tmp_path / "ct-config.tgz"), "-C", str(tmp_path), cfg.name], check=True)
    (tmp_path / "ct110").touch()
    r = subprocess.run(
        [str(REPO / "pve/install.sh"), "--add-guests", "--guests", "105", "--ops-guests", "none", "--yes"],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert r.returncode == 0, r.stderr
    assert set(ct_config(tmp_path)["guests"]) == {"103", "105"}
    assert "HA and replication unchanged" in r.stdout
    log = Path(env["LOG"]).read_text()
    assert "pct create 110" not in log
    assert "ha add" not in log and "pvesr create" not in log
    assert log.count("token add") == 2


def test_add_guests_never_creates_an_lxc(env, tmp_path):
    r = subprocess.run(
        [
            str(REPO / "pve/install.sh"),
            "--add-guests",
            "--ct",
            "110",
            "--guests",
            "103",
            "--ops-guests",
            "none",
            "--yes",
        ],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert r.returncode != 0
    assert "needs an existing running LXC" in r.stderr
    assert not (tmp_path / "ct110").exists()


def test_add_guests_shows_menus_with_changes_disabled_by_default(env, tmp_path):
    import pty

    cfg = tmp_path / "mcp-proxmox-secure"
    assert (
        run(
            env, cfg, "--guests", "103", "--ops-guests", "none", "--telegram-chat-id", "1", "--telegram-approver", "1"
        ).returncode
        == 0
    )
    (cfg / "secrets/telegram-bot-token").write_text("test-token\n")
    subprocess.run(["tar", "-czf", str(tmp_path / "ct-config.tgz"), "-C", str(tmp_path), cfg.name], check=True)
    (tmp_path / "ct110").touch()
    menu = tmp_path / "bin" / "whiptail"
    menu.write_text(
        '#!/bin/bash\necho "menu $*" >>"$LOG"\n'
        'if [[ ! -f $STATE/menu-used ]]; then touch "$STATE/menu-used"; echo 105 >&2; fi\n'
    )
    menu.chmod(0o755)
    master, slave = pty.openpty()
    try:
        r = subprocess.run(
            [str(REPO / "pve/install.sh"), "--add-guests", "--yes"],
            env=env,
            stdin=slave,
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        os.close(master)
        os.close(slave)
    assert r.returncode == 0, r.stderr
    assert set(ct_config(tmp_path)["guests"]) == {"103", "105"}
    log = Path(env["LOG"]).read_text()
    menus = [line for line in log.splitlines() if line.startswith("menu ")]
    assert len(menus) == 2
    assert "105 vm5 (qemu on nodo2) off" in menus[1]
    assert "ops 105" not in log


def test_asks_again_for_an_ip_without_prefix(env, tmp_path):
    """Regression: an address typed without /prefix used to abort the installer."""
    import pty

    token = tmp_path / "tg"
    token.write_text("123:abc\n")
    master, slave = pty.openpty()
    os.write(master, b"192.0.2.70\n192.0.2.70/24\n\n")  # last: permissions, keep the default
    r = subprocess.run(
        [
            str(REPO / "pve/install.sh"),
            "--server",
            "lxc",
            "--ct",
            "110",
            "--ct-gw",
            "192.0.2.1",
            "--ct-bridge",
            "vmbr0",
            "--ct-storage",
            "tank",
            "--ha",
            "no",
            "--replicate-to",
            "none",
            "--guests",
            "103",
            "--ops-guests",
            "none",
            "--telegram-token-file",
            str(token),
            "--telegram-chat-id",
            "1",
            "--telegram-approver",
            "1",
            "--yes",
        ],
        env=env,
        stdin=slave,
        capture_output=True,
        text=True,
        timeout=30,
    )
    os.close(master)
    os.close(slave)
    assert r.returncode == 0, r.stderr
    assert "'192.0.2.70' is not valid" in r.stderr
    assert "ip=192.0.2.70/24" in Path(env["LOG"]).read_text()


def test_rejects_ip_without_prefix_when_unattended(env, tmp_path):
    r = subprocess.run(
        [
            str(REPO / "pve/install.sh"),
            "--server",
            "lxc",
            "--ct",
            "110",
            "--ct-ip",
            "192.0.2.70",
            "--ct-gw",
            "192.0.2.1",
            "--guests",
            "103",
            "--ops-guests",
            "none",
            "--yes",
        ],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert r.returncode != 0 and "--ct-ip must be an IPv4 address with its prefix length" in r.stderr


def test_new_lxc_storage_must_exist_on_the_node(env, tmp_path):
    r = subprocess.run(
        [
            str(REPO / "pve/install.sh"),
            "--server",
            "lxc",
            "--ct",
            "110",
            "--ct-ip",
            "192.0.2.70/24",
            "--ct-gw",
            "192.0.2.1",
            "--ct-storage",
            "local-zfs",
            "--guests",
            "103",
            "--ops-guests",
            "none",
            "--yes",
        ],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert r.returncode != 0 and "--ct-storage must be one of: tank, local" in r.stderr


def test_vm_without_guest_agent_is_skipped_with_instructions(env, tmp_path):
    (tmp_path / "no-agent-105").touch()
    r = run(env, tmp_path / "cfg", "--guests", "103,105", "--ops-guests", "none")
    assert r.returncode == 0, r.stderr
    assert "no QEMU guest agent running, so they cannot be paired yet: 105" in r.stdout
    assert "apt install -y qemu-guest-agent" in r.stdout
    assert set(tomllib.loads((tmp_path / "cfg/config.toml").read_text())["guests"]) == {"103"}
    assert "qm set" not in Path(env["LOG"]).read_text()  # unattended: config left alone


def test_runs_without_a_checkout(env, tmp_path):
    """bash -c "$(curl .../install.sh)": the installer fetches the project and runs from it."""
    tarball = tmp_path / "src.tar.gz"
    subprocess.run(
        [
            "tar",
            "-czf",
            str(tarball),
            "--exclude=.git",
            "--exclude=.venv",
            "--transform",
            "s,^\\.,mcp-proxmox-secure-main,",
            "-C",
            str(REPO),
            ".",
        ],
        check=True,
    )
    script = (REPO / "pve/install.sh").read_text()
    out = tmp_path / "cfg"
    r = subprocess.run(
        [
            "bash",
            "-c",
            script,
            "bash",
            "--server",
            "none",
            "--mcp-ip",
            "192.0.2.70",
            "--out",
            str(out),
            "--yes",
            "--guests",
            "103",
            "--ops-guests",
            "none",
        ],
        env={**env, "MCP_SOURCE_URL": tarball.as_uri()},
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        cwd=tmp_path,
    )
    assert r.returncode == 0, r.stderr
    assert "downloading file://" in r.stdout
    assert set(tomllib.loads((out / "config.toml").read_text())["guests"]) == {"103"}


def test_vm_without_agent_rebooted_on_request_is_paired(env, tmp_path):
    import pty

    (tmp_path / "no-agent-105").touch()
    token = tmp_path / "tg"
    token.write_text("123:abc\n")
    master, slave = pty.openpty()
    os.write(master, b"yes\nyes\n\n")  # agent option, reboot, permissions (default)
    r = subprocess.run(
        [
            *CMD_NONE,
            str(tmp_path / "cfg"),
            "--guests",
            "103,105",
            "--ops-guests",
            "none",
            "--telegram-token-file",
            str(token),
            "--telegram-chat-id",
            "1",
            "--telegram-approver",
            "1",
        ],
        env=env,
        stdin=slave,
        capture_output=True,
        text=True,
        timeout=30,
    )
    os.close(master)
    os.close(slave)
    assert r.returncode == 0, r.stderr
    log = Path(env["LOG"]).read_text()
    assert "qm set 105 --agent enabled=1" in log and "qm reboot 105" in log
    assert set(tomllib.loads((tmp_path / "cfg/config.toml").read_text())["guests"]) == {"103", "105"}


def test_lost_token_secrets_are_replaced_only_when_asked(env, tmp_path):
    (tmp_path / "tok-read").touch()
    (tmp_path / "tok-ops").touch()
    r = run(env, tmp_path / "cfg", "--guests", "103", "--ops-guests", "none")
    assert r.returncode != 0 and "--rotate-tokens" in r.stderr
    assert "token remove" not in Path(env["LOG"]).read_text()

    r = run(env, tmp_path / "cfg", "--guests", "103", "--ops-guests", "none", "--rotate-tokens")
    assert r.returncode == 0, r.stderr
    assert "token remove mcp@pve read" in Path(env["LOG"]).read_text()
    assert (tmp_path / "cfg/secrets/pve-ops-token").read_text() == "mcp@pve!ops=secret-ops\n"


def test_reconfigure_telegram_keeps_what_is_left_empty(env, tmp_path):
    import pty

    out = tmp_path / "cfg"
    tg = ["--telegram-chat-id", "-100", "--telegram-approver", "42"]
    assert run(env, out, "--guests", "103", "--ops-guests", "none", *tg).returncode == 0
    (out / "secrets/telegram-bot-token").write_text("old\n")

    master, slave = pty.openpty()
    os.write(master, b"\n-200\n\n")  # token: keep, chat id: new, approvers: keep
    r = subprocess.run(
        [*CMD_NONE, str(out), "--guests", "none", "--reconfigure", "telegram"],
        env=env,
        stdin=slave,
        capture_output=True,
        text=True,
        timeout=30,
    )
    os.close(master)
    os.close(slave)
    assert r.returncode == 0, r.stderr
    cfg = tomllib.loads((out / "config.toml").read_text())
    assert cfg["telegram"]["chat_id"] == -200 and cfg["telegram"]["approver_ids"] == [42]
    assert (out / "secrets/telegram-bot-token").read_text() == "old\n"


def test_failed_lxc_run_is_resumed_without_new_tokens(env, tmp_path):
    lxc = [
        str(REPO / "pve/install.sh"),
        "--server",
        "lxc",
        "--ct",
        "110",
        "--yes",
        "--ha",
        "no",
        "--replicate-to",
        "none",
        "--ct-ip",
        "192.0.2.70/24",
        "--ct-gw",
        "192.0.2.1",
        "--guests",
        "103",
        "--ops-guests",
        "none",
        "--telegram-chat-id",
        "1",
        "--telegram-approver",
        "1",
    ]
    (tmp_path / "fail-push").touch()
    r = subprocess.run(lxc, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert r.returncode != 0 and "kept in" in r.stderr
    key = (tmp_path / "pending/mcp-proxmox-secure/ssh/mcp-read").read_text()

    (tmp_path / "fail-push").unlink()
    r = subprocess.run(lxc, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stderr
    assert "resuming" in r.stdout
    log = Path(env["LOG"]).read_text()
    assert log.count("token add") == 2 and log.count("pct create") == 1
    assert not (tmp_path / "pending").exists()
    assert ct_config(tmp_path)["guests"] == {"103": {"host": "192.0.2.103"}}
    pushed = subprocess.run(
        ["tar", "-xzO", "-f", str(tmp_path / "ct-config.tgz"), "mcp-proxmox-secure/ssh/mcp-read"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert pushed == key  # same key: guests paired in the failed run keep working


def test_node_maintenance_is_opt_in_and_can_be_removed(env, tmp_path):
    root = tmp_path / "noderoot"
    for d in ("root/.ssh", "usr/local/sbin", "etc/systemd/system", "etc/ssh"):
        (root / d).mkdir(parents=True)
    (root / "etc/ssh/ssh_host_ed25519_key.pub").write_text("ssh-ed25519 AAAAnode root@nodo\n")
    (root / "root/.ssh/authorized_keys").write_text("ssh-rsa AAAAother root@nodo2\n")
    (tmp_path / "bin/systemctl").write_text('#!/bin/bash\necho "systemctl $*" >>"$LOG"\n')
    (tmp_path / "bin/systemctl").chmod(0o755)
    env = {**env, "MCP_NODE_ROOT": str(root)}
    out = tmp_path / "cfg"
    keys = root / "root/.ssh/authorized_keys"

    assert run(env, out, "--guests", "none").returncode == 0
    assert "mcp-node" not in keys.read_text()  # off unless asked

    r = run(env, out, "--guests", "none", "--node-maintenance", "yes")
    assert r.returncode == 0, r.stderr
    lines = keys.read_text().splitlines()
    assert lines[0] == "ssh-rsa AAAAother root@nodo2"  # other keys untouched
    assert len(lines) == 2  # both nodes share the file here: one line, not two
    assert lines[1].startswith(
        'command="/usr/local/sbin/mcp-node-ops maintenance",restrict,from="192.0.2.70" ssh-ed25519 '
    )
    assert os.access(root / "usr/local/sbin/mcp-node-ops", os.X_OK)
    assert "systemctl enable mcp-node-resume.service" in Path(env["LOG"]).read_text()
    cfg = tomllib.loads((out / "config.toml").read_text())
    assert cfg["nodes"] == {
        "ssh_key": "/etc/mcp-proxmox-secure/ssh/mcp-node",
        "hosts": {"nodo1": "192.0.2.51", "nodo2": "192.0.2.50"},
    }
    assert "192.0.2.50 ssh-ed25519 AAAAnode" in (out / "ssh/known_hosts").read_text()

    assert run(env, out, "--guests", "none").returncode == 0  # a rerun keeps it
    assert "nodes" in tomllib.loads((out / "config.toml").read_text())

    assert run(env, out, "--guests", "none", "--node-maintenance", "no").returncode == 0
    assert keys.read_text() == "ssh-rsa AAAAother root@nodo2\n"
    assert not (out / "ssh/mcp-node").exists()  # so a line left in an unreachable node opens nothing
    assert "nodes" not in tomllib.loads((out / "config.toml").read_text())


def test_nodes_are_checked_with_their_published_host_key_before_any_change(env, tmp_path):
    known = tmp_path / "nodes/nodo2/ssh_known_hosts"
    known.parent.mkdir(parents=True)
    known.write_text("nodo2 ssh-ed25519 AAAAnode\n")
    (tmp_path / "no-ssh").touch()
    env = {**env, "PVE_NODES_DIR": str(tmp_path / "nodes")}
    r = run(env, tmp_path / "cfg", "--guests", "none", "--permissions", "grow-storage")
    assert r.returncode != 0 and "no root SSH from nodo1 to nodo2" in r.stderr and "pvecm updatecerts" in r.stderr
    args = (tmp_path / "ssh-args").read_text()
    assert f"HostKeyAlias=nodo2 -o UserKnownHostsFile={known} -o GlobalKnownHostsFile=none root@" in args
    log = Path(env["LOG"]).read_text() if Path(env["LOG"]).exists() else ""
    assert "role add" not in log and "acl modify" not in log


def test_growing_storage_shares_the_node_script_with_maintenance(env, tmp_path):
    root = tmp_path / "noderoot"
    for d in ("root/.ssh", "usr/local/sbin", "etc/systemd/system", "etc/ssh"):
        (root / d).mkdir(parents=True)
    (root / "etc/ssh/ssh_host_ed25519_key.pub").write_text("ssh-ed25519 AAAAnode root@node\n")
    (tmp_path / "bin/systemctl").write_text('#!/bin/bash\necho "systemctl $*" >>"$LOG"\n')
    (tmp_path / "bin/systemctl").chmod(0o755)
    env = {**env, "MCP_NODE_ROOT": str(root)}
    out, keys = tmp_path / "cfg", root / "root/.ssh/authorized_keys"

    def sections():
        return {"nodes", "grow"} & set(tomllib.loads((out / "config.toml").read_text()))

    r = run(env, out, "--guests", "none", "--permissions", "power,grow-storage")
    assert r.returncode == 0, r.stderr
    assert "permissions: power grow-storage" in r.stdout and granted(out) == ["power"] and sections() == {"grow"}
    assert keys.read_text().startswith('command="/usr/local/sbin/mcp-node-ops storage",restrict,from="192.0.2.70" ')
    assert "systemctl" not in Path(env["LOG"]).read_text()  # the boot service is only for maintenance
    assert "192.0.2.50 ssh-ed25519 AAAAnode" in (out / "ssh/known_hosts").read_text()

    assert run(env, out, "--guests", "none", "--node-maintenance", "yes").returncode == 0  # keeps grow-storage
    assert keys.read_text().startswith('command="/usr/local/sbin/mcp-node-ops maintenance storage",')
    assert len(keys.read_text().splitlines()) == 1 and sections() == {"nodes", "grow"}
    assert run(env, out, "--guests", "none", "--node-maintenance", "no").returncode == 0
    assert keys.read_text().startswith('command="/usr/local/sbin/mcp-node-ops storage",') and sections() == {"grow"}
    assert run(env, out, "--guests", "none", "--permissions", "power").returncode == 0
    assert keys.read_text() == "" and sections() == set()


def test_node_commands_are_opt_in_and_removable(env, tmp_path):
    root = tmp_path / "noderoot"
    for d in ("root/.ssh", "usr/local/sbin", "usr/local/lib", "etc/systemd/system", "etc/ssh"):
        (root / d).mkdir(parents=True)
    (root / "etc/ssh/ssh_host_ed25519_key.pub").write_text("ssh-ed25519 AAAAnode root@node\n")
    for name in ("systemctl", "logger"):
        (tmp_path / "bin" / name).write_text(f'#!/bin/bash\necho "{name} $*" >>"$LOG"\n')
        (tmp_path / "bin" / name).chmod(0o755)
    keys = root / "root/.ssh/authorized_keys"
    keys.write_text("ssh-rsa AAAAother root@nodo2\n")
    env = {**env, "MCP_NODE_ROOT": str(root)}
    out, script = tmp_path / "cfg", root / "usr/local/sbin/mcp-node-shell"
    where = ["--create-storage", "tank", "--create-template-storage", "local", "--create-bridge", "vmbr0"]

    assert run(env, out, "--guests", "none").returncode == 0
    assert "mcp-shell" not in keys.read_text() and not script.exists()  # off unless asked
    r = run(env, out, "--guests", "none", "--permissions", "all", *where)
    assert r.returncode == 0, r.stderr
    assert "pair-guests node-commands" in r.stdout and "mcp-shell" in keys.read_text() and script.exists()

    r = run(env, out, "--guests", "none", "--permissions", "power,node-commands")
    assert r.returncode == 0, r.stderr
    assert "permissions: power node-commands" in r.stdout and granted(out) == ["power"]
    lines = keys.read_text().splitlines()
    assert len(lines) == 2 and lines[1].startswith(
        r'command="/usr/local/sbin/mcp-node-shell \"$SSH_ORIGINAL_COMMAND\"",restrict,from="192.0.2.70" ssh-ed25519 '
    )
    assert tomllib.loads((out / "config.toml").read_text())["shell"] == {
        "ssh_key": "/etc/mcp-proxmox-secure/ssh/mcp-shell",
        "hosts": {"nodo1": "192.0.2.51", "nodo2": "192.0.2.50"},
    }
    assert "192.0.2.50 ssh-ed25519 AAAAnode" in (out / "ssh/known_hosts").read_text()
    # what sshd does with that line: the forced command, through the shell, with the client's command in the variable
    forced = lines[1].split('",restrict')[0].removeprefix('command="').replace('\\"', '"')
    forced = forced.replace("/usr/local/sbin/mcp-node-shell", str(script))
    cmd = "echo \"a  b\" '$HOME' | tr a z; exit 3"
    r = subprocess.run(["bash", "-c", forced], env={**env, "SSH_ORIGINAL_COMMAND": cmd}, capture_output=True, text=True)
    assert (r.stdout, r.returncode) == ("z  b $HOME\n", 3)

    assert run(env, out, "--guests", "none").returncode == 0  # a rerun keeps it, once
    assert keys.read_text().splitlines() == lines and (out / "ssh/mcp-shell").exists()
    assert run(env, out, "--guests", "none", "--permissions", "power").returncode == 0
    assert keys.read_text() == "ssh-rsa AAAAother root@nodo2\n" and not script.exists()
    assert not (out / "ssh/mcp-shell").exists()
    assert "shell" not in tomllib.loads((out / "config.toml").read_text())


def test_lxc_creation_is_opt_in_kept_and_removable(env, tmp_path):
    out, root = tmp_path / "cfg", tmp_path / "noderoot"
    for d in ("root/.ssh", "usr/local/sbin", "usr/local/lib", "etc/ssh"):
        (root / d).mkdir(parents=True)
    (root / "etc/ssh/ssh_host_ed25519_key.pub").write_text("ssh-ed25519 AAAAnode root@node\n")
    keys = root / "root/.ssh/authorized_keys"
    keys.write_text("ssh-rsa AAAAother root@nodo2\n")
    env = {**env, "MCP_NODE_ROOT": str(root)}
    log = Path(env["LOG"])
    where = ["--create-storage", "tank", "--create-template-storage", "local", "--create-bridge", "vmbr0"]

    assert run(env, out, "--guests", "none").returncode == 0
    assert "MCPCreate" not in log.read_text() and "mcp-create" not in keys.read_text()  # off unless asked

    r = run(env, out, "--guests", "none", "--create-lxc", "yes")
    assert r.returncode != 0 and "--create-storage must be one of: tank, local" in r.stderr  # no silent default
    assert "MCPCreate" not in log.read_text()

    r = run(env, out, "--guests", "none", "--create-lxc", "yes", *where)
    assert r.returncode == 0, r.stderr
    calls = log.read_text()
    for path, role in (
        ("/pool/mcp-created", "MCPCreateCT"),
        ("/storage/tank", "MCPCreateDisk"),
        ("/storage/local", "MCPCreateTemplate"),
        ("/sdn/zones/localnetwork/vmbr0", "MCPCreateNet"),
    ):
        # both: the token is privilege-separated; MCPRead again: a deeper path replaces inherited roles
        assert f"acl modify {path} -user mcp@pve -role MCPRead,{role}" in calls
        assert f"acl modify {path} -token mcp@pve!ops -role MCPRead,{role}" in calls
    assert "role add MCPCreateCT -privs VM.Allocate,VM.PowerMgmt,VM.Config.CPU," in calls
    assert "VM.Allocate" not in next(line for line in calls.splitlines() if "role add MCPOps" in line)
    lines = keys.read_text().splitlines()
    assert lines[0] == "ssh-rsa AAAAother root@nodo2" and len(lines) == 2
    assert lines[1].startswith(
        'command="/usr/local/sbin/mcp-create-ops create",restrict,from="192.0.2.70" ssh-ed25519 '
    )
    assert os.access(root / "usr/local/sbin/mcp-create-ops", os.X_OK)
    lib = root / "usr/local/lib/mcp-create"
    assert (lib / "from").read_text() == "192.0.2.70\n"
    assert (lib / "mcp-ops.pub").read_text() == (out / "ssh/mcp-ops.pub").read_text()
    assert not (lib / "mcp-ops").exists()  # public keys only
    want = {
        "ssh_key": "/etc/mcp-proxmox-secure/ssh/mcp-create",
        "storage": "tank",
        "template_storage": "local",
        "bridge": "vmbr0",
        "hosts": {"nodo1": "192.0.2.51", "nodo2": "192.0.2.50"},
    }
    assert tomllib.loads((out / "config.toml").read_text())["create"] == want

    r = run(env, out, "--guests", "none")  # a rerun keeps it
    assert r.returncode == 0, r.stderr
    assert tomllib.loads((out / "config.toml").read_text())["create"] == want

    (tmp_path / "acl.json").write_text(
        """[{"path":"/pool/mcp-created","type":"token","ugid":"mcp@pve!ops","roleid":"MCPCreateCT"},
        {"path":"/","type":"user","ugid":"mcp@pve","roleid":"MCPRead"},
        {"path":"/storage/x","type":"user","ugid":"someone@pve","roleid":"MCPCreateDisk"}]"""
    )
    assert run(env, out, "--guests", "none", "--create-lxc", "no").returncode == 0
    deleted = [line for line in log.read_text().splitlines() if "acl delete" in line]
    assert deleted == ["pveum acl delete /pool/mcp-created -token mcp@pve!ops -role MCPCreateCT"]
    assert keys.read_text() == "ssh-rsa AAAAother root@nodo2\n" and not lib.exists()
    keys.write_text("ssh-ed25519 AAAAx mcp-create\n")  # a node that could not be reached last time
    assert run(env, out, "--guests", "none", "--create-lxc", "no").returncode == 0
    assert keys.read_text() == ""
    assert "create" not in tomllib.loads((out / "config.toml").read_text())


def test_pairing_existing_guests_shares_the_node_script_with_creation(env, tmp_path):
    out, root = tmp_path / "cfg", tmp_path / "noderoot"
    for d in ("root/.ssh", "usr/local/sbin", "usr/local/lib", "etc/ssh"):
        (root / d).mkdir(parents=True)
    (root / "etc/ssh/ssh_host_ed25519_key.pub").write_text("ssh-ed25519 AAAAnode root@node\n")
    keys = root / "root/.ssh/authorized_keys"
    env = {**env, "MCP_NODE_ROOT": str(root)}
    where = ["--create-storage", "tank", "--create-template-storage", "local", "--create-bridge", "vmbr0"]

    def sections():
        return {"create", "pair"} & set(tomllib.loads((out / "config.toml").read_text()))

    r = run(env, out, "--guests", "none", "--permissions", "power,pair-guests")
    assert r.returncode == 0, r.stderr
    assert "permissions: power pair-guests" in r.stdout and granted(out) == ["power"] and sections() == {"pair"}
    assert keys.read_text().startswith('command="/usr/local/sbin/mcp-create-ops pair",restrict,from="192.0.2.70" ')
    assert not (root / "usr/local/lib/mcp-create/mcp-ops.pub").exists()  # no commands: read-only pairing
    assert "MCPCreate" not in Path(env["LOG"]).read_text()  # no new privilege in the token

    r = run(env, out, "--guests", "none", "--create-lxc", "yes", *where)  # keeps pair-guests
    assert r.returncode == 0, r.stderr
    assert (
        keys.read_text().startswith('command="/usr/local/sbin/mcp-create-ops create pair",')
        and len(keys.read_text().splitlines()) == 1
    )
    assert sections() == {"create", "pair"}

    assert run(env, out, "--guests", "none", "--create-lxc", "no").returncode == 0
    assert keys.read_text().startswith('command="/usr/local/sbin/mcp-create-ops pair",') and sections() == {"pair"}
    assert run(env, out, "--guests", "none", "--permissions", "power").returncode == 0
    assert keys.read_text() == "" and sections() == set()
    assert not (root / "usr/local/sbin/mcp-create-ops").exists()
    assert not (out / "ssh/mcp-create").exists()

    # uncommented by hand above the generated part: kept as a choice, but not duplicated
    config = out / "config.toml"
    mine = '[pair]\nssh_key = "x"\n# my nodes\n[pair.hosts]\n# first\nnode1 = "192.0.2.10"\n\n'
    config.write_text(mine + config.read_text())
    assert run(env, out, "--guests", "none").returncode == 0
    cfg = tomllib.loads(config.read_text())
    assert set(cfg["pair"]["hosts"]) == {"nodo1", "nodo2"} and "# first" not in config.read_text()
    assert cfg["server"] and run(env, out, "--guests", "none", "--permissions", "none").returncode == 0
    assert sections() == set()


def granted(out):
    return tomllib.loads((out / "config.toml").read_text())["permissions"]["granted"]


LEGACY = ["power", "snapshots", "config", "replication", "ha-rules", "cluster-shutdown", "commands"]


def test_permissions_are_kept_narrowed_and_restored(env, tmp_path):
    out, log = tmp_path / "cfg", Path(env["LOG"])
    r = run(env, out, "--guests", "103", "--ops-guests", "103")
    assert r.returncode == 0, r.stderr
    assert granted(out) == LEGACY and "ops 103" in log.read_text()

    # written by hand above the generated part: respected, and not duplicated
    config = out / "config.toml"
    generated = config.read_text().replace("[permissions]\ngranted = ", "# old ")
    config.write_text('[permissions]\n# mine\ngranted=[\n  "power",\n] # only this\n' + generated)
    assert run(env, out, "--guests", "none").returncode == 0
    assert granted(out) == ["power"]
    assert run(env, out, "--guests", "none", "--permissions", ",".join(LEGACY)).returncode == 0
    log.unlink()

    # an installation from before this choice: a plain re-run changes nothing
    config.write_text(config.read_text().replace("[permissions]\ngranted = ", "# old "))
    assert run(env, out, "--guests", "none").returncode == 0
    assert granted(out) == LEGACY and "acl delete" not in log.read_text()

    acl = [("/vms", "MCPOps"), ("/", "MCPHARules"), ("/nodes", "MCPPower"), ("/", "MCPRead")]
    (tmp_path / "acl.json").write_text(
        json.dumps(
            [{"path": p, "type": "token", "ugid": "mcp@pve!ops", "roleid": r} for p, r in acl]
            + [{"path": "/vms", "type": "user", "ugid": "mcp@pve2", "roleid": "MCPPower"}]  # not ours
        )
    )
    log.unlink()
    r = run(env, out, "--guests", "103", "--ops-guests", "103", "--permissions", "snapshots,power")
    assert r.returncode == 0, r.stderr
    calls = log.read_text()
    assert granted(out) == ["power", "snapshots"] and "permissions: power snapshots" in r.stdout
    assert "role add MCPOps -privs VM.PowerMgmt,VM.Snapshot,VM.Snapshot.Rollback\n" in calls
    assert [line.split("delete ")[1] for line in calls.splitlines() if "acl delete" in line] == [
        "/ -token mcp@pve!ops -role MCPHARules",
        "/nodes -token mcp@pve!ops -role MCPPower",
    ]
    assert "MCPHARules" not in calls.split("acl delete /nodes")[1]  # not granted again
    assert not (out / "ssh/mcp-ops").exists() and "ops 103" not in calls  # the root key is really gone
    assert "paired read-only" in r.stdout

    log.unlink()
    r = run(env, out, "--guests", "none", "--permissions", "none")
    assert r.returncode == 0, r.stderr
    calls = log.read_text()
    assert granted(out) == [] and "none (read only)" in r.stdout
    assert "acl delete /vms -token mcp@pve!ops -role MCPOps" in calls and "role add MCPOps" not in calls
    assert "acl modify /vms -user mcp@pve -role MCPRead\n" in calls
    assert run(env, out, "--guests", "none").returncode == 0
    assert granted(out) == []  # none is kept too

    r = run(env, out, "--guests", "none", "--permissions", ",".join(LEGACY))
    assert r.returncode == 0, r.stderr
    assert granted(out) == LEGACY and (out / "ssh/mcp-ops").exists() and "Pair again" in r.stdout


def test_permissions_are_validated_before_anything_changes(env, tmp_path):
    for args in (["--permissions", "power,root"], ["--reconfigure", "permissions"], ["--reconfigure", "x"]):
        r = run(env, tmp_path / "cfg", "--guests", "none", *args)
        assert r.returncode != 0 and "permissions" in r.stderr, args
    assert not (tmp_path / "cfg").exists()


def test_reconfigure_permissions_explains_and_asks(env, tmp_path):
    import pty

    out = tmp_path / "cfg"
    args = ["--guests", "none", "--telegram-chat-id", "1", "--telegram-approver", "1"]
    assert run(env, out, *args).returncode == 0
    (out / "secrets/telegram-bot-token").write_text("123:abc\n")
    master, slave = pty.openpty()
    os.write(master, b"power,rooot\npower, commands\n")
    r = subprocess.run(
        [*CMD_NONE, str(out), *args, "--reconfigure", "permissions"],
        env=env, stdin=slave, capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    os.close(master)
    os.close(slave)
    assert r.returncode == 0, r.stderr
    assert "'power,rooot' is not valid" in r.stderr and granted(out) == ["power", "commands"]
    for name in [*LEGACY, "node-maintenance", "grow-storage", "create-lxc", "pair-guests", "node-commands"]:
        assert f"\n  {name} " in r.stdout, name


def test_new_lxc_with_a_leftover_replication_job_is_warned_not_reused(env, tmp_path):
    (tmp_path / "repl").touch()  # a job 110-0 left from an earlier guest 110
    r = subprocess.run(
        [
            *[str(REPO / "pve/install.sh"), "--server", "lxc", "--ct", "110", "--yes", "--ha", "no"],
            *["--ct-ip", "192.0.2.70/24", "--ct-gw", "192.0.2.1", "--ct-storage", "tank", "--ct-bridge", "vmbr0"],
            *["--telegram-chat-id", "1", "--telegram-approver", "1", "--replicate-to", "nodo2", "--guests", "none"],
        ],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    assert r.returncode == 0, r.stderr
    assert "WARNING: replication job 110-0 is left from an earlier guest 110" in r.stdout
    assert "create-local-job" not in Path(env["LOG"]).read_text()


def test_every_run_updates_the_roles(env, tmp_path):
    out = tmp_path / "cfg"
    assert run(env, out, "--guests", "none").returncode == 0
    assert run(env, out, "--guests", "none").returncode == 0
    roles = [line for line in Path(env["LOG"]).read_text().splitlines() if "role add MCPOps" in line]
    assert len(roles) == 2 and all("VM.Replicate" in line for line in roles)
    log = Path(env["LOG"]).read_text()
    assert log.count("role add MCPHARules -privs Sys.Console") == 2
    assert log.count("acl modify / -token mcp@pve!ops -role MCPHARules -propagate 0") == 2
    # an ACL on /nodes replaces what / grants there: without MCPRead every node read is a 403
    assert "acl modify /nodes -user mcp@pve -role MCPRead,MCPPower" in Path(env["LOG"]).read_text()


def test_add_client_creates_one_more_named_token(env, tmp_path):
    out = tmp_path / "cfg"
    first = run(env, out, "--guests", "none")
    assert first.returncode == 0 and "Client token for claude-code" in first.stdout
    r = run(env, out, "--guests", "none", "--add-client", "codex")
    assert r.returncode == 0, r.stderr
    assert "Client token for codex" in r.stdout and 'bearer_token_env_var = "PROXMOX_MCP_TOKEN"' in r.stdout
    clients = tomllib.loads((out / "config.toml").read_text())["clients"]
    assert set(clients) == {"claude-code", "codex"}
    old = clients["codex"]
    assert run(env, out, "--guests", "none", "--add-client", "codex").returncode == 0  # replaces its token
    clients = tomllib.loads((out / "config.toml").read_text())["clients"]
    assert set(clients) == {"claude-code", "codex"} and clients["codex"] != old
    assert run(env, out, "--guests", "none", "--add-client", "Bad Name").returncode != 0


def test_homeassistant_is_opt_in_kept_and_removable(env, tmp_path):
    out = tmp_path / "cfg"
    assert run(env, out, "--guests", "none").returncode == 0
    assert "homeassistant" not in tomllib.loads((out / "config.toml").read_text())
    token = tmp_path / "ha-token"
    token.write_text("ha-secret\n")
    ha = ("--homeassistant", "http://192.0.2.30:8123/", "--ha-token-file", str(token), "--ha-vmid", "101")
    r = run(env, out, "--guests", "none", *ha)
    assert r.returncode == 0, r.stderr
    cfg = tomllib.loads((out / "config.toml").read_text())
    assert cfg["homeassistant"] == {
        "url": "http://192.0.2.30:8123",
        "token_file": "/etc/mcp-proxmox-secure/secrets/homeassistant-token",
        "vmid": 101,
    }
    assert (out / "secrets/homeassistant-token").read_text() == "ha-secret\n"
    assert run(env, out, "--guests", "none").returncode == 0  # a later run keeps it
    assert tomllib.loads((out / "config.toml").read_text())["homeassistant"]["vmid"] == 101
    assert run(env, out, "--guests", "none", "--homeassistant", "not a url").returncode != 0
    assert run(env, out, "--guests", "none", "--homeassistant", "none").returncode == 0
    assert "homeassistant" not in tomllib.loads((out / "config.toml").read_text())
    assert not (out / "secrets/homeassistant-token").exists()


def test_tls_domain_gets_a_certificate_in_the_lxc_with_the_token_on_stdin(env, tmp_path):
    lxc = [
        str(REPO / "pve/install.sh"),
        "--server",
        "lxc",
        "--ct",
        "110",
        "--yes",
        "--ha",
        "no",
        "--replicate-to",
        "none",
    ]
    new = ["--ct-ip", "192.0.2.70/24", "--ct-gw", "192.0.2.1", "--ct-storage", "tank", "--ct-bridge", "vmbr0"]
    tg = ["--telegram-chat-id", "-100", "--telegram-approver", "42", "--guests", "none"]
    token = tmp_path / "cf"
    token.write_text("cf-secret\n")
    zone = "0123456789abcdef0123456789abcdef"
    tls = ["--tls-domain", "mcp.example.com", "--tls-cf-token-file", str(token), "--tls-cf-zone-id", zone]

    def go(*args):
        return subprocess.run([*lxc, *args], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)

    assert go(*new, *tg, "--tls-domain", "not a name").returncode != 0
    r = go(*new, *tg, *tls)
    assert r.returncode == 0, r.stderr
    log = Path(env["LOG"]).read_text()
    assert f"tls mcp.example.com {zone} cf-secret" in log
    assert "cf-secret" not in log.replace(f"tls mcp.example.com {zone} cf-secret", "")  # only via stdin
    (tmp_path / "cert").touch()  # issued: a later run needs no token
    r = go("--guests", "none", "--tls-domain", "mcp.example.com")
    assert r.returncode == 0, r.stderr
    assert "tls mcp.example.com - \n" in Path(env["LOG"]).read_text() + "\n"
    assert go("--guests", "none", "--tls-domain", "none").returncode == 0
    assert "tls none" in Path(env["LOG"]).read_text()


def test_tls_domain_needs_the_lxc_server(env, tmp_path):
    r = run(env, tmp_path / "cfg", "--guests", "none", "--tls-domain", "mcp.example.com")
    assert r.returncode != 0 and "--server lxc" in r.stderr

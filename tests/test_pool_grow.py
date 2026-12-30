"""Exercise mcp-node-ops storage verbs through the SSH command interface."""

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "pve" / "mcp-node-ops"
GIB = 1024**3
CURRENT = 20 * GIB
UUID = "abcdef-0123-4567-89ab-cdef-0123-456789"
GROW = f"pool-grow tank 4 {UUID} {CURRENT}"
ONLINE = "zpool online -e tank /dev/mapper/vg-data"

STUBS = {
    "hostname": "echo node1",
    "logger": ":",
    "sleep": ":",
    "readlink": """
case "$2" in
/dev/mapper/vg-data|/dev/vg/data) echo /dev/dm-7 ;;
*) echo "$2" ;;
esac""",
    "lvs": r"""
if [[ $* == *" lv_size "* ]]; then echo "  $(cat "$STATE/lv")"; exit; fi
uuid=${LV_UUID:-abcdef-0123-4567-89ab-cdef-0123-456789}
echo "  ${LV_PATH:-/dev/vg/data}|vg|data|$uuid|${LAYOUT:-linear}|$(cat "$STATE/lv")" """,
    "vgs": """
free=$((32 * GIB - $(cat "$STATE/lv")))
if [[ $* == *vg_size,* ]]; then echo "  $((40 * GIB)) $free ${EXTENT:-4194304}"; else echo "  $free"; fi""",
    "lvextend": """
[[ -n $LVM_SUPPRESS_FD_WARNINGS ]] || echo "File descriptor 9 leaked on lvextend invocation." >&2
[[ $FAIL != lvextend ]] || exit 1
echo "${2%b}" > "$STATE/lv"
[[ $FAIL != resume ]]""",
    "zpool": """
size=$(cat "$STATE/pool")
case "$*" in
"list -Hp -o health,size,free tank")
  echo "${HEALTH:-ONLINE} $size $((size - 10 * GIB))" ;;
"list -vHP tank") echo tank; echo "${DEVICES:-/dev/mapper/vg-data}" ;;
"list -Hp -o size tank") echo "$size" ;;
"list -H -o health tank") echo ONLINE ;;
"online -e tank /dev/mapper/vg-data")
  [[ $FAIL != online ]] || exit 1
  if [[ $FAIL != stalled ]]; then
    echo "$(($(cat "$STATE/lv") - GIB))" > "$STATE/pool"
  fi ;;
*) exit 1 ;;
esac""",
}


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in STUBS.items():
        stub = bin_dir / name
        stub.write_text(f'#!/bin/bash\necho "{name} $*" >>"$LOG"\n{body.strip()}\n')
        stub.chmod(0o755)
    (tmp_path / "lv").write_text(str(CURRENT))
    (tmp_path / "pool").write_text(str(19 * GIB))
    return {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "STATE": str(tmp_path),
        "LOG": str(tmp_path / "calls.log"),
        "GIB": str(GIB),
        "MCP_NODE_STATE_DIR": str(tmp_path / "var"),
    }


def run(env, ssh=GROW, grants=("storage",)):
    return subprocess.run(
        ["bash", str(SCRIPT), *grants],
        env=dict(env, SSH_ORIGINAL_COMMAND=ssh),
        capture_output=True,
        text=True,
    )


def mutations(env):
    return [
        line for line in Path(env["LOG"]).read_text().splitlines() if line.startswith(("lvextend ", "zpool online"))
    ]


def test_status(env):
    r = run(env, "pool-status tank")
    assert r.returncode == 0, r.stderr
    info = json.loads(r.stdout)
    sizes = dict(pool_size=19, pool_free=9, lv_size=20, vg_size=40, vg_free=12, reserve=2)
    assert info == dict(pool="tank", vg="vg", lv="data", lv_uuid=UUID, **{k: v * GIB for k, v in sizes.items()})
    assert all(type(info[k]) is int for k in sizes)
    assert not mutations(env)


@pytest.mark.parametrize("add", [4, 10])
def test_grow(env, add):
    r = run(env, f"pool-grow tank {add} {UUID} {CURRENT}")
    assert r.returncode == 0, r.stderr
    assert mutations(env) == [f"lvextend -L {(20 + add) * GIB}b vg/data", ONLINE]
    assert f"volume vg/data: 20.0 GiB -> {20 + add}.0 GiB" in r.stdout
    assert f"pool tank: 19.0 GiB -> {19 + add}.0 GiB (ONLINE)" in r.stdout
    assert f"volume group vg: {12 - add}.0 GiB unassigned" in r.stdout
    assert "leaked" not in r.stdout + r.stderr


def test_replay(env):
    assert run(env).returncode == 0
    Path(env["LOG"]).write_text("")
    r = run(env)
    assert r.returncode != 0 and "changed size" in r.stderr
    assert not mutations(env)


@pytest.mark.parametrize(
    ("command", "settings", "reason"),
    [
        (f"pool-grow missing 4 {UUID} {CURRENT}", {}, "no ZFS pool"),
        (GROW, {"HEALTH": "DEGRADED"}, "not ONLINE"),
        (GROW, {"DEVICES": "mirror-0\n/dev/mapper/vg-data\n/dev/sdb"}, "single device"),
        (GROW, {"DEVICES": "/dev/mapper/vg-data\nlogs\n/dev/sdb"}, "single device"),
        (GROW, {"LV_PATH": "/dev/vg/other"}, "not an LVM volume"),
        (GROW, {"LAYOUT": "thin"}, "only linear"),
        (GROW, {"LAYOUT": "striped"}, "only linear"),
        (f"pool-grow tank 11 {UUID} {CURRENT}", {}, "not enough"),
        (f"pool-grow tank 4 {UUID} {CURRENT - 1}", {}, "changed size"),
        (GROW, {"LV_UUID": "other"}, "another volume"),  # same name and size, not what was approved
        (GROW, {"EXTENT": str(8 * GIB)}, "multiple"),  # LVM would round up beyond the approved size
    ],
)
def test_refused(env, command, settings, reason):
    env.update(settings)
    r = run(env, command)
    assert r.returncode != 0 and reason in r.stderr
    assert not mutations(env)


@pytest.mark.parametrize(
    "command",
    [
        "pool-status",
        "pool-status tank extra",
        "pool-grow tank 4",
        f"pool-grow tank 4 {CURRENT}",
        GROW + " extra",
        *[f"pool-grow {name} 4 {UUID} {CURRENT}" for name in ("-tank", "1tank", "tank;id", "a" * 65)],
        *[f"pool-grow tank {size} {UUID} {CURRENT}" for size in ("0", "-1", "1.5", "08", "4;id", "1000000")],
        *[f"pool-grow tank 4 {UUID} {size}" for size in ("0", "-1", "1.5", "08", "4;id")],
    ],
)
def test_bad_words(env, command):
    r = run(env, command)
    assert r.returncode != 0
    assert "zpool " not in Path(env["LOG"]).read_text()
    assert not mutations(env)


@pytest.mark.parametrize("failure", ["lvextend", "resume", "online", "stalled"])
def test_failure(env, failure):
    env["FAIL"] = failure
    r = run(env)
    assert r.returncode != 0
    extend = f"lvextend -L {24 * GIB}b vg/data"
    if failure == "lvextend":
        assert mutations(env) == [extend]
        assert "did not change" in r.stderr
    else:  # resume: LVM recorded the new size and then failed
        assert mutations(env) == ([extend] if failure == "resume" else [extend, ONLINE])
        assert "volume vg/data ALREADY GREW" in r.stderr and ONLINE in r.stderr


def test_one_growth_at_a_time(env):
    (Path(env["STATE"]) / "var").mkdir()
    (Path(env["PATH"].split(":")[0]) / "flock").write_text("#!/bin/bash\nexit 1\n")
    (Path(env["PATH"].split(":")[0]) / "flock").chmod(0o755)
    r = run(env)
    assert (
        r.returncode != 0 and "another pool is being grown" in r.stderr and not Path(env["LOG"]).read_text().count("lv")
    )


@pytest.mark.parametrize(
    ("grants", "command"),
    [(grants, command) for grants in [(), ("maintenance",)] for command in ["pool-status tank", GROW]]
    + [(("storage",), command) for command in ("status", "start yes")],
)
def test_permissions(env, grants, command):
    r = run(env, command, grants)
    assert r.returncode != 0 and "permission is off" in r.stderr
    assert not mutations(env)

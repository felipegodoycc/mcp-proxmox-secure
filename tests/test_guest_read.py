"""The guest-side read dispatcher: allowed verbs build the expected command, anything else is refused."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "guest" / "mcp-guest-read"


def run(request: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    allow = tmp_path / "logs.allow"
    allow.write_text("/var/log/app.log\n")
    env = {**os.environ, "MCP_GUEST_DRY_RUN": "1", "MCP_GUEST_LOGS_ALLOW": str(allow)}
    return subprocess.run(["bash", str(SCRIPT), request], env=env, capture_output=True, text=True, check=False)


@pytest.mark.parametrize(
    ("request_line", "expected"),
    [
        ("units", "systemctl list-units --type=service --all --no-pager --no-legend"),
        ("status n8n.service", "systemctl status --no-pager --lines=0 -- n8n.service"),
        ("journal - 50 -", "journalctl --no-pager -o short-iso -n 50"),
        ("journal nginx 10 err", "journalctl --no-pager -o short-iso -n 10 -u nginx -p err"),
        ("docker-logs web_1 20", "logs --timestamps --tail 20 -- web_1"),
        ("log /var/log/app.log 5", "tail -n 5 -- /var/log/app.log"),
    ],
)
def test_allowed(request_line: str, expected: str, tmp_path: Path) -> None:
    if request_line.startswith("docker") and subprocess.run(["which", "docker"], capture_output=True).returncode:
        pytest.skip("docker not installed")
    res = run(request_line, tmp_path)
    assert res.returncode == 0, res.stderr
    assert expected in res.stdout


@pytest.mark.parametrize(
    "request_line",
    [
        "",
        "rm -rf /",
        "units extra",
        "status --help",
        "status a;reboot",
        "status $(reboot)",
        "journal - 0 -",
        "journal - 99999 -",
        "journal - 10 loud",
        "journal --vacuum-size=1 10 -",
        "log /etc/shadow 10",
        "log /var/log/../../etc/shadow 10",
        "log /var/log/app.log* 10",
        "docker-logs -f 10",
        "x" * 600,
    ],
)
def test_refused(request_line: str, tmp_path: Path) -> None:
    res = run(request_line, tmp_path)
    assert res.returncode == 2
    assert "mcp-guest-read:" in res.stderr
    assert res.stdout == ""

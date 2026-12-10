from mcp_proxmox_secure.redact import MAX_OUTPUT, redact


def test_masks_common_secrets() -> None:
    text = "\n".join(
        [
            "DB_POSTGRESDB_PASSWORD=hunter2",
            'api_key: "abc123"',
            "Authorization: Bearer abcdefghijklmnop",
            "postgres://n8n:s3cret@10.0.0.5:5432/n8n",
            "token=PVEAPIToken=mcp@pve!read=12345678-1234-1234-1234-123456789012",
            "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----",
            "key sk-ant-abcdefghijklmnopqrstuv",
        ]
    )
    out = redact(text)
    for secret in ("hunter2", "abc123", "abcdefghijklmnop", "s3cret", "123456789012", "AAAA", "sk-ant-abc"):
        assert secret not in out
    assert "postgres://n8n:***@10.0.0.5" in out


def test_keeps_normal_logs() -> None:
    line = "Dec 10 12:00:01 n8n systemd[1]: Started n8n.service - n8n workflow automation."
    assert redact(line) == line


def test_truncates_from_the_start() -> None:
    out = redact("a" * (MAX_OUTPUT + 10) + "END")
    assert out.endswith("END")
    assert out.startswith("[output truncated")

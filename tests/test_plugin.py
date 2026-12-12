import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_skills_have_matching_frontmatter():
    skills = sorted((ROOT / "skills").glob("*/SKILL.md"))
    assert len(skills) >= 10
    for f in skills:
        head = f.read_text().split("---")[1]
        assert re.search(rf"^name: {f.parent.name}$", head, re.M), f
        assert re.search(r"^description: .{20,1024}$", head, re.M), f


def test_manifests_agree_on_name_and_version():
    claude = json.loads((ROOT / ".claude-plugin/plugin.json").read_text())
    portable = json.loads((ROOT / "plugin.json").read_text())
    market = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text())
    version = re.search(r'__version__ = "(.+)"', (ROOT / "src/mcp_proxmox_secure/__init__.py").read_text())[1]
    assert claude["name"] == portable["name"] == market["plugins"][0]["name"]
    assert claude["version"] == portable["version"] == version
    assert claude["userConfig"]["token"]["sensitive"] is True

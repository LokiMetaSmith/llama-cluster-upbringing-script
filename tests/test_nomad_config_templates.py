"""Regression tests for Nomad agent-config templates.

Guards against structural defects in the HCL agent-config templates that
`nomad validate` cannot catch (it only validates job files). Notably, HCL
agent config only permits a single top-level `client`, `server`, and
`telemetry` block each; a previously committed template carried a second
`client` block appended solely to inject zigbee coordinator metadata,
which made the rendered config invalid.
"""

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
NOMAD_TEMPLATE_DIR = REPO_ROOT / "ansible" / "roles" / "nomad" / "templates"

# Templates that render a full Nomad agent config.
AGENT_CONFIG_TEMPLATES = [
    "server.hcl.j2",
    "client.hcl.j2",
    "nomad.hcl.server.j2",
]

# HCL agent-config blocks that may appear at most once at top level.
SINGLETON_TOP_LEVEL_BLOCKS = ["client", "server", "telemetry"]


def _strip_comments_and_jinja(text: str) -> str:
    text = re.sub(r"#.*", "", text)
    # Remove jinja control tags but keep block structure markers intact.
    text = re.sub(r"\{[%{].*?[%}]\}", "", text, flags=re.DOTALL)
    return text


@pytest.mark.parametrize("template_name", AGENT_CONFIG_TEMPLATES)
@pytest.mark.parametrize("block", SINGLETON_TOP_LEVEL_BLOCKS)
def test_single_top_level_block(template_name: str, block: str) -> None:
    template_path = NOMAD_TEMPLATE_DIR / template_name
    if not template_path.exists():
        pytest.skip(f"{template_name} not present")

    content = _strip_comments_and_jinja(template_path.read_text())
    matches = re.findall(rf"^{block}\s*\{{", content, flags=re.MULTILINE)
    assert len(matches) <= 1, (
        f"{template_name} contains {len(matches)} top-level '{block}' blocks; "
        f"Nomad agent config allows at most one. Merge metadata into the "
        f"existing '{block}' block instead of appending a new one."
    )


@pytest.mark.parametrize("template_name", AGENT_CONFIG_TEMPLATES)
def test_docker_allow_caps_includes_sys_chroot(template_name: str) -> None:
    """in.tftpd --secure needs CAP_SYS_CHROOT; keep it in the allowlist."""
    template_path = NOMAD_TEMPLATE_DIR / template_name
    if not template_path.exists():
        pytest.skip(f"{template_name} not present")

    content = template_path.read_text()
    allow_caps_lines = re.findall(r"allow_caps\s*=\s*\[(.*?)\]", content)
    for line in allow_caps_lines:
        assert "SYS_CHROOT" in line, (
            f"{template_name} allow_caps is missing SYS_CHROOT; the PXE "
            f"container's in.tftpd --secure chroot fails with EPERM without it."
        )
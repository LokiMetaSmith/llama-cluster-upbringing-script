import os
import re

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_DIR = os.path.abspath(
    os.path.join(BASE_DIR, '../../ansible/roles/nomad/templates')
)

HCL_TEMPLATES = ['client.hcl.j2', 'server.hcl.j2', 'nomad.hcl.server.j2']


def _read(name):
    path = os.path.join(TEMPLATE_DIR, name)
    assert os.path.exists(path), f"Template not found: {path}"
    with open(path) as f:
        return f.read()


def test_docker_allow_caps_include_sys_chroot():
    """The docker plugin allow_caps list must permit SYS_CHROOT in every
    HCL template: task containers use chroot-based sandboxing."""
    for name in HCL_TEMPLATES:
        content = _read(name)
        assert 'SYS_CHROOT' in content, (
            f"{name}: allow_caps is missing SYS_CHROOT"
        )


def test_allow_caps_lists_are_in_sync():
    """The three HCL templates duplicate the docker allow_caps list; it must
    not drift between client, server, and the combined server template."""
    lists = []
    for name in HCL_TEMPLATES:
        match = re.search(r'allow_caps\s*=\s*(\[[^\]]*\])', _read(name))
        assert match, f"{name}: no allow_caps list found"
        lists.append(match.group(1))
    assert len(set(lists)) == 1, f"allow_caps drift between templates: {lists}"


def test_nomad_service_waits_for_docker():
    """nomad.service.j2 must order startup after docker.service (the docker
    task driver needs the daemon). Mirrors the systemd drop-in deployed by
    ansible/roles/nomad/tasks/main.yaml."""
    content = _read('nomad.service.j2')
    wants = [l for l in content.splitlines() if l.startswith('Wants=')]
    after = [l for l in content.splitlines() if l.startswith('After=')]
    assert wants and 'docker.service' in wants[0], (
        "Wants= line must include docker.service"
    )
    assert after and 'docker.service' in after[0], (
        "After= line must include docker.service"
    )
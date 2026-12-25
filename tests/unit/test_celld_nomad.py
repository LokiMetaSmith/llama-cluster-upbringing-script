import os

import jinja2
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _render(**kwargs):
    tpl_path = os.path.join(
        REPO_ROOT, "ansible", "roles", "celld", "templates", "celld.nomad.j2"
    )
    env = jinja2.Environment()
    tpl = env.from_string(open(tpl_path, "r", encoding="utf-8").read())
    return tpl.render(**kwargs)


def test_celld_endpoint_uses_stable_minio_host_not_per_host_cluster_ip():
    # The celld role runs on every host (hosts: all), so cluster_ip is the
    # *rendering* host's Tailscale IP. MinIO is a count=1 service on the
    # controller, so a worker-rendered job must still point at minio_host.
    rendered = _render(
        cluster_ip="100.64.0.3",  # a worker
        minio_host="100.64.0.1",
        minio_api_port=9002,
        celld_port=8084,
    )
    assert '"--endpoint", "http://100.64.0.1:9002"' in rendered
    assert "100.64.0.3" not in rendered


def test_celld_endpoint_defaults_to_controller_when_minio_host_unset():
    rendered = _render(cluster_ip="100.64.0.4", celld_port=8084)
    assert '"--endpoint", "http://100.64.0.1:9002"' in rendered


def test_celld_port_defaults_to_8084_everywhere():
    rendered = _render(minio_host="100.64.0.1")
    assert "8080" not in rendered
    assert rendered.count("8084") >= 3  # network port, --listen, --advertise


def test_celld_has_restart_and_check_restart():
    rendered = _render(minio_host="100.64.0.1", celld_port=8084)
    assert "restart {" in rendered
    assert "check_restart {" in rendered
    assert 'timeout  = "5s"' in rendered


def test_minio_host_defined_in_group_vars():
    with open(os.path.join(REPO_ROOT, "group_vars", "all.yaml"), "r", encoding="utf-8") as handle:
        vars_ = yaml.safe_load(handle)
    assert vars_["minio_host"] == "100.64.0.1"
    assert vars_["celld_port"] == 8084

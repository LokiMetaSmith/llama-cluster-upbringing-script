import json
import os

import jinja2
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def test_self_improve_role_and_playbook_yaml_and_nomad_tls_invariants():
    role_tasks_path = os.path.join(REPO_ROOT, "ansible", "roles", "self_improve", "tasks", "main.yaml")
    playbook_path = os.path.join(REPO_ROOT, "playbooks", "services", "self_improve.yaml")

    with open(role_tasks_path, "r", encoding="utf-8") as handle:
        role_tasks = yaml.safe_load(handle)
    with open(playbook_path, "r", encoding="utf-8") as handle:
        playbook = yaml.safe_load(handle)

    assert isinstance(role_tasks, list) and len(role_tasks) >= 5
    assert isinstance(playbook, list) and playbook[0]["roles"] == ["self_improve"]

    nomad_tasks = [
        task for task in role_tasks
        if isinstance(task, dict) and "nomad job run" in str(task.get("ansible.builtin.command", ""))
    ]
    assert len(nomad_tasks) == 1
    assert nomad_tasks[0].get("environment") == "{{ nomad_cli_env }}"
    assert "become" not in nomad_tasks[0]


def test_pi_models_template_renders_valid_json():
    tpl_path = os.path.join(REPO_ROOT, "ansible", "roles", "self_improve", "templates", "pi_models.json.j2")
    env = jinja2.Environment()
    tpl = env.from_string(open(tpl_path, "r", encoding="utf-8").read())

    rendered_default = json.loads(tpl.render(cluster_ip="100.64.0.1", smol_agent_server_port=8091))
    assert "cluster-local" in rendered_default["providers"]
    assert rendered_default["providers"]["cluster-local"]["baseUrl"] == "http://100.64.0.1:8091/v1"
    assert "strix-halo" not in rendered_default["providers"]

    rendered_strix = json.loads(
        tpl.render(
            cluster_ip="100.64.0.1",
            smol_agent_server_port=8091,
            self_improve_strix_halo_base_url="http://192.168.1.229:8080/v1",
        )
    )
    assert "strix-halo" in rendered_strix["providers"]


def test_nomad_templates_have_prestart_and_poststop_tasks():
    for name in ("self-improve-loop.nomad.j2", "meta-reflect.nomad.j2"):
        path = os.path.join(REPO_ROOT, "ansible", "jobs", name)
        content = open(path, "r", encoding="utf-8").read()
        assert 'hook    = "prestart"' in content
        assert 'task "self-configure"' in content
        assert "self_configure.py" in content
        assert "default('auto')" in content
        assert 'hook    = "poststop"' in content
        assert "safe-outputs-sweeper" in content
        assert "--sweep-dir" in content
        assert "cli.cert.pem" in content
        assert "cli.key.pem" in content
        assert "/cert.pem" not in content
        assert "/key.pem" not in content


def test_bootstrap_manifests_and_provisioning_include_self_improve():
    for rel_path in ("playbook.yaml", "playbooks/controller.yaml", "scripts/test_playbooks_dry_run.sh"):
        path = os.path.join(REPO_ROOT, rel_path)
        content = open(path, "r", encoding="utf-8").read()
        assert "playbooks/services/self_improve.yaml" in content, f"{rel_path} missing self_improve.yaml"

    prov_path = os.path.join(REPO_ROOT, "scripts", "provisioning.py")
    prov_content = open(prov_path, "r", encoding="utf-8").read()
    assert prov_content.count("playbooks/services/self_improve.yaml") >= 2
    assert "/monitor" in prov_content
    assert "/cluster_viz" in prov_content


def test_memory_data_and_agent_factory_role_invariants():
    nomad_tasks_path = os.path.join(REPO_ROOT, "ansible", "roles", "nomad", "tasks", "main.yaml")
    nomad_tasks = yaml.safe_load(open(nomad_tasks_path, "r", encoding="utf-8"))
    vol_task = next(t for t in nomad_tasks if isinstance(t, dict) and t.get("name") == "Create subdirectories for Nomad volumes")
    assert "memory-data" not in vol_task["loop"]
    mem_vol_task = next(t for t in nomad_tasks if isinstance(t, dict) and "memory-data" in str(t.get("ansible.builtin.file", "")))
    assert mem_vol_task["ansible.builtin.file"]["owner"] == "1000"
    assert mem_vol_task["ansible.builtin.file"]["group"] == "1000"

    mem_tasks_path = os.path.join(REPO_ROOT, "ansible", "roles", "memory_service", "tasks", "main.yaml")
    mem_tasks = yaml.safe_load(open(mem_tasks_path, "r", encoding="utf-8"))
    mem_role_vol = next(t for t in mem_tasks if isinstance(t, dict) and "memory-data" in str(t.get("ansible.builtin.file", "")))
    assert mem_role_vol["ansible.builtin.file"]["owner"] == "1000"
    assert mem_role_vol["ansible.builtin.file"]["group"] == "1000"

    mem_handlers_path = os.path.join(REPO_ROOT, "ansible", "roles", "memory_service", "handlers", "main.yaml")
    mem_handlers = yaml.safe_load(open(mem_handlers_path, "r", encoding="utf-8"))
    run_handler = next(h for h in mem_handlers if isinstance(h, dict) and h.get("name") == "Run memory service job")
    assert run_handler.get("environment") == "{{ nomad_cli_env }}"
    assert "become" not in run_handler

    pipecat_tasks_path = os.path.join(REPO_ROOT, "ansible", "roles", "pipecatapp", "tasks", "main.yaml")
    pipecat_content = open(pipecat_tasks_path, "r", encoding="utf-8").read()
    assert "/var/lib/agent-factory" in pipecat_content
    assert "/intents" in pipecat_content

    load_tpl_path = os.path.join(REPO_ROOT, "ansible", "templates", "shared", "load_image_task.nomad.j2")
    load_tpl = open(load_tpl_path, "r", encoding="utf-8").read()
    assert "ctr -n nomad.slice" in load_tpl
    assert "docker images -q" in load_tpl
    assert "${TAR_" not in load_tpl

    dockerfile_core_path = os.path.join(REPO_ROOT, "ansible", "roles", "tool_server", "files", "Dockerfile.core")
    dockerfile_core = open(dockerfile_core_path, "r", encoding="utf-8").read()
    assert "aiohttp" in dockerfile_core
    assert "openssh-client" in dockerfile_core


def test_memory_graph_and_submodule_guards_and_prefer_strong():
    mg_dockerfile = open(
        os.path.join(REPO_ROOT, "pipecatapp", "memory_graph_service", "Dockerfile"),
        "r",
        encoding="utf-8",
    ).read()
    assert "mcp[cli]<2" in mg_dockerfile
    assert "server:asgi_app" in mg_dockerfile

    mg_tasks = yaml.safe_load(
        open(
            os.path.join(REPO_ROOT, "ansible", "roles", "memory_graph", "tasks", "main.yaml"),
            "r",
            encoding="utf-8",
        )
    )
    mg_deploy = next(t for t in mg_tasks if isinstance(t, dict) and t.get("name") == "Deploy memory-graph Nomad job")
    assert mg_deploy.get("environment") == "{{ nomad_cli_env }}"
    assert "become" not in mg_deploy

    openjules_tasks = yaml.safe_load(
        open(
            os.path.join(REPO_ROOT, "ansible", "roles", "openjules", "tasks", "main.yaml"),
            "r",
            encoding="utf-8",
        )
    )
    assert any(isinstance(t, dict) and t.get("register") == "openjules_src" for t in openjules_tasks)
    oj_tpl = next(t for t in openjules_tasks if isinstance(t, dict) and t.get("name") == "Create OpenJules Nomad job file")
    assert oj_tpl.get("when") == "openjules_src.stat.exists"

    poly_tasks = yaml.safe_load(
        open(
            os.path.join(REPO_ROOT, "ansible", "roles", "polyphony", "tasks", "main.yaml"),
            "r",
            encoding="utf-8",
        )
    )
    assert any(isinstance(t, dict) and t.get("register") == "polyphony_bin" for t in poly_tasks)
    poly_tpl = next(t for t in poly_tasks if isinstance(t, dict) and t.get("name") == "Create Polyphony Nomad job file")
    assert poly_tpl.get("when") == "polyphony_bin.stat.exists"

    for tpl_name in ("self-improve-loop.nomad.j2", "meta-reflect.nomad.j2"):
        content = open(os.path.join(REPO_ROOT, "ansible", "jobs", tpl_name), "r", encoding="utf-8").read()
        assert "SELF_IMPROVE_PREFER_STRONG" in content

    zpm_tasks = yaml.safe_load(
        open(
            os.path.join(REPO_ROOT, "ansible", "roles", "zero_point_modulator", "tasks", "main.yaml"),
            "r",
            encoding="utf-8",
        )
    )
    assert any(isinstance(t, dict) and t.get("register") == "zpm_src" for t in zpm_tasks)
    zpm_tpl = next(t for t in zpm_tasks if isinstance(t, dict) and t.get("name") == "Create ZPM Nomad job file")
    assert zpm_tpl.get("when") == "zpm_src.stat.exists and zpm_src.stat.isdir"

    tml_tpl = open(
        os.path.join(REPO_ROOT, "ansible", "jobs", "tml-interaction.nomad.j2"),
        "r",
        encoding="utf-8",
    ).read()
    assert "ggml-org/llama.cpp:server" in tml_tpl
    assert "ggerganov/llama.cpp" not in tml_tpl


def test_forgejo_and_prometheus_templates_and_alerts():
    forgejo_tpl = open(
        os.path.join(REPO_ROOT, "ansible", "roles", "forgejo", "templates", "forgejo.nomad.j2"),
        "r",
        encoding="utf-8",
    ).read()
    assert "FORGEJO__server__SSH_LISTEN_PORT" in forgejo_tpl
    assert "FORGEJO__security__INSTALL_LOCK" in forgejo_tpl
    assert "/api/v1/version" in forgejo_tpl

    env = jinja2.Environment()
    prom_src = open(
        os.path.join(REPO_ROOT, "ansible", "roles", "monitoring", "templates", "prometheus.yml.j2"),
        "r",
        encoding="utf-8",
    ).read()
    prom_no_tok = yaml.safe_load(
        env.from_string(prom_src).render(cluster_ip="100.64.0.1", consul_http_port=8500, pipecat_port=8007)
    )
    job_names = [j["job_name"] for j in prom_no_tok["scrape_configs"]]
    assert "pipecat-app" in job_names
    pipecat_job = next(j for j in prom_no_tok["scrape_configs"] if j["job_name"] == "pipecat-app")
    assert pipecat_job["metrics_path"] == "/metrics/"
    assert "token" not in prom_no_tok["scrape_configs"][0]["consul_sd_configs"][0]

    prom_with_tok = yaml.safe_load(
        env.from_string(prom_src).render(
            cluster_ip="100.64.0.1",
            consul_http_port=8500,
            pipecat_port=8007,
            consul_sd_token="test-token-123",
        )
    )
    assert prom_with_tok["scrape_configs"][0]["consul_sd_configs"][0]["token"] == "test-token-123"
    assert prom_with_tok["alerting"]["alertmanagers"][0]["consul_sd_configs"][0]["token"] == "test-token-123"

    alerts_src = open(
        os.path.join(REPO_ROOT, "ansible", "roles", "monitoring", "templates", "alerting_rules.yml.j2"),
        "r",
        encoding="utf-8",
    ).read()
    alerts_parsed = yaml.safe_load(env.from_string(alerts_src).render())
    alert_names = {
        rule["alert"]
        for grp in alerts_parsed["groups"]
        for rule in grp.get("rules", [])
    }
    assert "SelfImproveCircuitBreakerActive" in alert_names
    assert "ClusterServicesFailedHigh" in alert_names


def test_self_improve_forgejo_token_file_and_apply_enabled():
    for tpl_name in ("self-improve-loop.nomad.j2", "meta-reflect.nomad.j2"):
        content = open(os.path.join(REPO_ROOT, "ansible", "jobs", tpl_name), "r", encoding="utf-8").read()
        assert "FORGEJO_TOKEN_FILE" in content

    group_vars = yaml.safe_load(
        open(os.path.join(REPO_ROOT, "group_vars", "all.yaml"), "r", encoding="utf-8")
    )
    assert group_vars["self_improve_open_pr"] is True
    assert group_vars["self_improve_apply_intents"] is True
    assert group_vars["agent_factory_forgejo_token_file"] == "/var/lib/agent-factory/forgejo_token"


def test_monitoring_stack_mtls_consul_alertmanager_node_exporter_and_dashboard():
    server_hcl = open(
        os.path.join(REPO_ROOT, "ansible", "roles", "nomad", "templates", "server.hcl.j2"),
        "r",
        encoding="utf-8",
    ).read()
    assert "prometheus_metrics" in server_hcl
    assert "prometheus_metrics         = true" in server_hcl or "prometheus_metrics = true" in server_hcl

    env = jinja2.Environment()
    prom_src = open(
        os.path.join(REPO_ROOT, "ansible", "roles", "monitoring", "templates", "prometheus.yml.j2"),
        "r",
        encoding="utf-8",
    ).read()
    rendered_yml = env.from_string(prom_src).render(
        cluster_ip="100.64.0.1",
        consul_http_port=8500,
        pipecat_port=8007,
        nomad_protocol="https",
        consul_sd_token="tok-abc",
    )
    assert "${1}" not in rendered_yml
    prom_cfg = yaml.safe_load(rendered_yml)
    nomad_job = next(j for j in prom_cfg["scrape_configs"] if j["job_name"] == "nomad")
    assert nomad_job["scheme"] == "https"
    assert nomad_job["tls_config"] == {
        "ca_file": "/etc/prometheus/nomad-tls/ca.pem",
        "cert_file": "/etc/prometheus/nomad-tls/cli.cert.pem",
        "key_file": "/etc/prometheus/nomad-tls/cli.key.pem",
    }
    assert "insecure_skip_verify" not in nomad_job["tls_config"]

    consul_job = next(j for j in prom_cfg["scrape_configs"] if j["job_name"] == "consul")
    assert consul_job["relabel_configs"][0]["replacement"] == "$1:8500"
    assert consul_job["authorization"] == {"type": "Bearer", "credentials": "tok-abc"}

    prom_nomad_tpl = open(
        os.path.join(REPO_ROOT, "ansible", "roles", "monitoring", "templates", "prometheus.nomad.j2"),
        "r",
        encoding="utf-8",
    ).read()
    assert "/etc/prometheus/nomad-tls" in prom_nomad_tpl
    assert 'options = ["rbind", "ro"]' in prom_nomad_tpl
    assert 'file "' not in prom_nomad_tpl
    assert "/cert.pem" not in prom_nomad_tpl
    assert "/key.pem" not in prom_nomad_tpl

    am_nomad_tpl = open(
        os.path.join(REPO_ROOT, "ansible", "roles", "monitoring", "templates", "alertmanager.nomad.j2"),
        "r",
        encoding="utf-8",
    ).read()
    assert "host_network = true" in am_nomad_tpl
    assert "--web.listen-address=" in am_nomad_tpl

    ne_nomad_tpl = open(
        os.path.join(REPO_ROOT, "ansible", "roles", "monitoring", "templates", "node-exporter.nomad.j2"),
        "r",
        encoding="utf-8",
    ).read()
    assert "host_network = true" in ne_nomad_tpl
    assert 'options = ["rbind", "ro"]' in ne_nomad_tpl
    assert "network_mode" not in ne_nomad_tpl
    assert "readonly = true" not in ne_nomad_tpl

    dash = json.loads(
        open(
            os.path.join(REPO_ROOT, "ansible", "roles", "monitoring", "files", "self_improve_dashboard.json"),
            "r",
            encoding="utf-8",
        ).read()
    )
    assert dash["uid"] == "self-improve-cluster"
    exprs = {t["expr"] for p in dash["panels"] for t in p.get("targets", [])}
    assert {"cluster_services_by_state", "self_improve_circuit_breaker_active", "self_improve_runs_24h", "up"}.issubset(exprs)

    mon_tasks_text = open(
        os.path.join(REPO_ROOT, "ansible", "roles", "monitoring", "tasks", "main.yml"),
        "r",
        encoding="utf-8",
    ).read()
    assert "self_improve_dashboard.json" in mon_tasks_text
    assert "prometheus/tls" in mon_tasks_text
    assert "cli.cert.pem" in mon_tasks_text
    assert "cli.key.pem" in mon_tasks_text
    assert mon_tasks_text.count('environment: "{{ nomad_cli_env }}"') >= 4


def test_traefik_influxdb_mcp_server_templates_and_tls_invariants():
    traefik_tpl = open(
        os.path.join(REPO_ROOT, "ansible", "roles", "traefik", "templates", "traefik.nomad.j2"),
        "r",
        encoding="utf-8",
    ).read()
    assert 'mode = "host"' in traefik_tpl
    assert "host_network = true" in traefik_tpl
    assert "--configFile=/local/traefik.yml" in traefik_tpl
    assert 'directory: "/local/dynamic"' in traefik_tpl
    assert "/local/certs/mesh/tls.crt" in traefik_tpl
    assert "consul_bootstrap_token" in traefik_tpl
    assert "network_mode" not in traefik_tpl
    assert "readonly = false" not in traefik_tpl

    influx_tpl = open(
        os.path.join(REPO_ROOT, "ansible", "roles", "influxdb", "templates", "influxdb.nomad.j2"),
        "r",
        encoding="utf-8",
    ).read()
    assert 'mode = "host"' in influx_tpl
    assert "host_network = true" in influx_tpl
    assert "INFLUXD_HTTP_BIND_ADDRESS" in influx_tpl

    mcp_tpl = open(
        os.path.join(REPO_ROOT, "ansible", "roles", "mcp_server", "templates", "mcp_server.nomad.j2"),
        "r",
        encoding="utf-8",
    ).read()
    assert 'command    = "uvicorn"' not in mcp_tpl
    assert '"uvicorn", "app:app"' in mcp_tpl
    assert "docker image inspect" in mcp_tpl

    for rel in (
        ("ansible", "roles", "traefik", "tasks", "main.yml"),
        ("ansible", "roles", "influxdb", "tasks", "main.yaml"),
        ("ansible", "roles", "mcp_server", "tasks", "main.yaml"),
        ("ansible", "roles", "mcp_server", "handlers", "main.yaml"),
    ):
        txt = open(os.path.join(REPO_ROOT, *rel), "r", encoding="utf-8").read()
        assert 'environment: "{{ nomad_cli_env }}"' in txt
        assert "/etc/nomad.d/tls/cert.pem" not in txt
        assert "/etc/nomad.d/tls/key.pem" not in txt

    yml_block = traefik_tpl.split("data = <<-EOF", 1)[1].split("EOF", 1)[0]
    jenv = jinja2.Environment()
    jenv.filters["bool"] = bool
    rendered_yml = jenv.from_string(yml_block).render(
        traefik_acme_enabled=False,
        traefik_bind_address="100.64.0.1",
        cluster_ip="100.64.0.1",
        consul_http_port=8500,
        nomad_datacenters=["dc1"],
    )
    parsed_traefik = yaml.safe_load(rendered_yml)
    assert set(parsed_traefik["entryPoints"].keys()) == {"web", "websecure", "traefik"}


def test_pipecatapp_sync_excludes_mtac_data_and_creates_redeploy_dir():
    tasks_txt = open(
        os.path.join(REPO_ROOT, "ansible", "roles", "pipecatapp", "tasks", "main.yaml"),
        "r",
        encoding="utf-8",
    ).read()
    assert "--exclude=mtac_data" in tasks_txt
    assert "/redeploy" in tasks_txt

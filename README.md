<div align="center">

<img src="./assets/llama_icon.png" width="128" height="128" alt="Llama Cluster Logo">

<h1>Distributed Conversational AI Pipeline</h1>

<p>
  <b>A stateful, embodied AI agent pipeline on a cluster of legacy computers, powered by Ansible, Nomad, Consul, and Pipecat.</b>
</p>

<p>
  <a href="#1-system-requirements">Requirements</a> •
  <a href="#2-project-structure">Structure</a> •
  <a href="#3-initial-machine-setup">Setup</a> •
  <a href="#4-easy-bootstrap-single-server-setup">Bootstrap</a> •
  <a href="#5-expanding-the-control-plane-adding-controllers">Expanding</a> •
  <a href="#6-agent-architecture-the-twinservice--workflow-engine">Agent Arch</a> •
  <a href="#8-ai-service-deployment">Deployment</a>
</p>

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![Ansible](https://img.shields.io/badge/ansible-%231A1918.svg?style=flat&logo=ansible&logoColor=white)](https://www.ansible.com/)
[![Nomad](https://img.shields.io/badge/nomad-%23000000.svg?style=flat&logo=hashicorp&logoColor=white)](https://www.nomadproject.io/)

</div>

<hr>

It uses Ansible for automated provisioning, Nomad for cluster orchestration, and
a state-of-the-art AI stack to create a responsive, streaming, and embodied
voice agent. For a detailed technical description of the system's layers, see
the [Holistic Project Architecture](docs/manual/ARCHITECTURE.md) document or explore
the comprehensive [Thematic Manuals Index](docs/manual/README.md).

## 1. System Requirements

- **Cluster Nodes:** 3 to 20 legacy desktop computers (Intel Core 2 Duo or similar, 8GB RAM, SSD recommended).
- **Control Node:** A machine to run Ansible for provisioning.
- **Recommended OS:** Debian Trixie, minimal install with SSH server.

## 2. Project Structure

A brief overview of the key directories in this repository:

- **/ansible**: Contains all Ansible playbooks, roles, and templates for provisioning and deploying the entire system.
  - **/ansible/roles**: Individual, reusable components for managing specific parts of the system (e.g., `nomad`, `consul`, `pipecatapp`).
  - **/ansible/roles/pipecatapp/files**: The core Python source code for the conversational agent, including `app.py`, `memory.py`, and the `tools` directory.
- **/pipecatapp/workflows**: Contains YAML definitions for the agent's behavior and thought processes (e.g., `default_agent_loop.yaml`).
- **/verification**: Scripts and tools for verifying the system's frontend and functionality.
- **/prompt_engineering**: Scripts and tools for evaluating and improving the AI's prompts using evolutionary algorithms.
- **/reflection**: Scripts related to the agent's self-reflection and self-healing capabilities.
- **/scripts**: Utility and linting scripts for maintaining code quality.
- **/testing**: Contains unit and integration tests for the various components of the project.
- **/*.yaml**: Top-level Ansible playbook files (e.g., `playbook.yaml`, `heal_cluster.yaml`).
- **/group_vars**: Ansible configuration files that apply to all hosts, such as `all.yaml` and `models.yaml`.

## 3. Initial Machine Setup

> **SECURITY WARNING:** Before provisioning any machines, it is strongly recommended to isolate your cluster network. Operating an autonomous AI agent on your primary home network presents significant risks. See the **[Network Isolation Guide](docs/manual/NETWORK_ISOLATION.md)** for instructions on setting up a secure DMZ/VLAN.

Setting up a new cluster involves two main methods: a one-time manual setup for the first node, and a fully automated setup for all subsequent nodes.

### 3.1. Manual Setup (First Node / PXE Server)

The first node in your cluster requires a manual OS installation. This node will
later be configured by Ansible to act as the PXE/iPXE boot server for all other
nodes.

1. **Install Debian Trixie:** Perform a standard, minimal installation of Debian Trixie with an SSH server.
2. **Clone this repository:** `git clone <repo_url>`
3. **Configure Initial Settings:** Enter the `initial-setup` directory and edit
   the `setup.conf` file. You must provide the machine's desired `HOSTNAME`, a
   static IP address, and the `CONTROL_NODE_IP` (which should be the static IP
   of this same machine, as it will become the control node).
4. **Run Setup Script:** Execute the script with root privileges: `sudo bash setup.sh`
5. **Reboot.**

After rebooting, this node is ready for Ansible provisioning (see Section 4).
It should be designated as both a `controller_node` and your `pxe_server` in
the Ansible inventory.

### 3.2. Automated Setup (All Other Nodes)

Once your first node has been provisioned by Ansible and the `pxe_server` role has been applied to it, you can automatically install Debian on all other bare-metal machines in your cluster.

This system uses an advanced iPXE-over-HTTP method that is significantly faster
and more reliable than traditional PXE. For detailed instructions on how to
apply the Ansible role and prepare the client machines for network booting, see
the **[iPXE Boot Server Setup Guide](docs/manual/PXE_BOOT_SETUP.md)**.

## 4. Easy Bootstrap (Single-Server Setup)

For development, testing, or bootstrapping the very first node of a new
cluster, you can use the provided bootstrap script. This is the recommended
method for getting started.

1. **On your control node, install Git:** `sudo apt install git -y`
2. **Clone this repository.**
3. **Run the Bootstrap Script:**
   This script is a powerful wrapper around Ansible that handles all necessary steps to configure the local machine as a fully-functional, standalone agent, a cluster controller, or a new worker node.

   **Basic Usage:**

   ```bash
   ./bootstrap.sh
   ```

   - **What this does:** By default, the script runs the complete end-to-end
     process to configure the local machine as a standalone agent and control
     node. It invokes a series of Ansible playbooks that install and configure
     all necessary system components (Consul, Nomad, Docker) and deploy the AI
     agent services.
   - You will be prompted for your `sudo` password, as the script needs
     administrative privileges to install and configure software.

   **Common Flags for Customizing the Bootstrap Process:**

   You can control the behavior of the bootstrap script with the following flags:

   - `--role <role>`: Specify the role for the node.
     - `all` (default): Full setup for a standalone control node.
     - `controller`: Sets up only the core infrastructure services (Consul, Nomad, etc.).
     - `worker`: Configures the node as a worker and requires `--controller-ip`.
   - `--controller-ip <ip>`: The IP address of the main controller node. **Required** when `--role` is `worker`.
   - `--user <user>`: Specify the target user for Ansible (default: `pipecatapp`).
   - `--tags <tag1,tag2>`: Run only specific parts of the Ansible playbook (e.g., `--tags nomad` would only run the Nomad configuration tasks).
   - `--external-model-server`: Skips the download and build steps for large
     language models. This is ideal for development or if you are using a remote
     model server.
   - `--purge-jobs`: Stops and purges all running Nomad jobs before starting the
     bootstrap process, ensuring a clean deployment.
   - `--leave-services-running`: Do not clean up Nomad and Consul data on
     startup (useful for restarts without state loss).
   - `--system-cleanup`: **Use with caution.** Aggressively cleans Docker
     resources, Apt cache, and logs to free up disk space on the host machine.
   - `--clean`: **Use with caution.** This will permanently delete all untracked
     files in the repository (`git clean -fdx`), restoring it to a pristine
     state.
   - `--debug`: Enables verbose Ansible logging (`-vvvv`) and saves the full
     output to `playbook_output.log`.
   - `--verbose [level]`: Set verbosity level (0-4). Default 0, or 3 if flag is
     used without value.
   - `--continue`: If a previous bootstrap run failed, this flag will resume the
     process from the last successfully completed playbook, saving significant
     time.
   - `--benchmark`: Run benchmark tests during deployment.
   - `--deploy-docker`: Deploy the pipecat application using Docker (Default).
   - `--run-local`: Deploy the pipecat application using local `raw_exec`
     (useful for debugging without Docker rebuilds).
   - `--container`: Run the entire infrastructure inside a single large
     container (experimental).
   - `--home-assistant-debug`: Enable debug mode for Home Assistant integrations.
   - `--watch <target>`: Pause for inspection after the specified target (task/role) completes.

This single node is now ready to be used as a standalone conversational AI agent. It can also serve as the primary "seed" node for a larger cluster:

- **1-Node MVP to Multi-Node Expansion:** `./bootstrap.sh` (and `./bootstrap.sh --cluster-only`) provisions the Tailscale/Headscale mesh, Consul (with ACL token persistence), SeaweedFS shared POSIX storage (`/mnt/seaweedfs` with dynamic `000` -> `010` replication), Nomad (with `spread` scheduling, `120s` heartbeat grace, and `containerd-driver`), self-healing IPFS (`8092`/`5001`), the World Model (`/api/world-model/state`), and Ask Ternlight (`/api/docs/search`).
- **Cluster References:** See [`docs/SEAWEEDFS_STORAGE.md`](docs/SEAWEEDFS_STORAGE.md) for distributed storage, [`docs/CLUSTER_SERVICES.md`](docs/CLUSTER_SERVICES.md) for all service ports and health checks, and [`docs/HOUSEHOLD_PARTNER_ARCHITECTURE.md`](docs/HOUSEHOLD_PARTNER_ARCHITECTURE.md) for per-machine federation profiles, the single-copy `HouseholdVault`, passive learning, and the `cluster-partner` MCP server.

To expand your cluster, see the advanced guide below.

## 4. Advanced: Multi-Node Cluster Provisioning & Lifecycle Management

The repository supports a distributed multi-node mesh topology where each machine joins the encrypted Tailscale/Headscale WireGuard overlay, shares Nomad/Consul orchestrator state, and runs a local cluster frontend on port `8007`.

### 4.1. Cluster Health & Lifecycle Management (`cluster_ctl.sh`)

Use the unified [`scripts/cluster_ctl.sh`](scripts/cluster_ctl.sh) tool to monitor and manage all nodes across the cluster:

```bash
# Complete cluster audit (WireGuard mesh, Consul health, Nomad nodes, Web frontends)
./scripts/cluster_ctl.sh status

# Verify distributed job sharing across worker nodes
./scripts/cluster_ctl.sh test-job

# Synchronize git repository across all cluster nodes
./scripts/cluster_ctl.sh sync
```

### 4.2. Onboarding an Edge or Worker Node (`join_worker.sh`)

To onboard any worker or edge node running on the local network (e.g. at `192.168.1.183`):

```bash
./scripts/join_worker.sh --worker-ip 192.168.1.183 --node-id 1
```

This automated script:

- Calibrates system time using Chrony/NTP to prevent GPG signature verification errors.
- Assigns non-conflicting hostnames (`pipecat-1-worker`) and underlay IP aliases (`10.0.0.51`).
- Enrolls the worker into the encrypted Tailscale/Headscale mesh (`100.64.0.2`).
- Distributes Consul and Nomad Root CAs and client mutual TLS certificates.
- Configures and starts Consul & Nomad client services, and launches the local Pipecat frontend.

### 4.3. Automated Zero-Touch ISO Installation

For bare-metal deployments without manual post-install steps:

1. Extract the cluster credentials bundle from the controller:

   ```bash
   ./scripts/extract_cluster_keys.sh --output /tmp/cluster_keys_bundle
   ```

2. Burn a bootable USB drive with auto-enrollment credentials:

   ```bash
   cd os-image && sudo ./build_iso.sh --flash --inject /tmp/cluster_keys_bundle
   ```

   *(Or pre-bake directly into an unattended ISO: `sudo ./build_iso.sh --keys-bundle /tmp/cluster_keys_bundle`)*
3. Boot the target machine. On first boot, the system automatically steps the clock, enrolls into the mesh, imports mTLS certificates, registers with Nomad/Consul, and launches the local frontend. See [`os-image/README.md`](os-image/README.md) and [`docs/manual/SECURITY_KEY_BOOTSTRAPPING.md`](docs/manual/SECURITY_KEY_BOOTSTRAPPING.md) for full details.

### 4.4. Manual Playbook Provisioning (`inventory.yaml`)

   Run the following command from the root of this repository. This will configure the initial control node(s) and prepare the cluster for auto-expansion.

   ```bash
   ansible-playbook -i inventory.yaml playbook.yaml --ask-become-pass
   ```

- **`--ask-become-pass`**: This flag is important. It will prompt you for your `sudo` password, which Ansible needs to perform administrative tasks.
- **What this does:** This playbook not only aconfigures the cluster services (Consul, Nomad, etc.) but also automatically bootstraps the primary control node into a fully autonomous AI agent by deploying the necessary AI services.

## 5. Expanding the Control Plane (Adding Controllers)

This cluster is designed for resilience and scalability. As your needs grow, you may need to add more controller nodes to the control plane for higher availability. This process is fully automated.

**To promote an existing worker node to a controller:**

1. **Ensure the worker is part of the cluster:** The node you wish to promote must already be a provisioned worker and visible in `nomad node status`.
2. **Run the promotion playbook:**

   ```bash
   ansible-playbook playbooks/promote_controller.yaml
   ```

3. **Enter the hostname:** You will be prompted to enter the exact hostname of the worker node you want to promote (e.g., `worker1`).

The playbook will handle everything:

- It safely modifies the `inventory.yaml` file to move the node from the `workers` group to the `controller_nodes` group.
- It stops the services on the target node, cleans up the old worker-specific state, and re-runs the `consul` and `nomad` configuration roles to re-provision it as a server.
- The node will automatically rejoin the cluster as a controller, strengthening the control plane.

## 6. Agent Architecture: The `TwinService` & Workflow Engine

The core of this application is the `TwinService`, which now orchestrates the agent's behavior using a flexible **Workflow Engine**. Instead of a hardcoded logic loop, the agent's thought process is defined in declarative YAML files (e.g., `pipecatapp/workflows/default_agent_loop.yaml`).

### 6.1. Workflow Engine

The agent uses a graph-based workflow engine where nodes represent steps in the thought process (e.g., "Summarize", "Reason", "Execute Tool").

- **Default Workflow:** A tiered agent loop that summarizes input and generates a response using a mixture of expert models.
- **Extensibility:** You can define custom workflows to create agents with different capabilities (e.g., a "Researcher" workflow that prioritizes browsing and summarization).

### 6.2. Memory

- **Short-Term:** Remembers the last 10 conversational turns in a simple list.
- **Long-Term:** Uses a FAISS vector store or a remote PMM Memory Service to remember key facts. It performs a semantic search over this memory to retrieve relevant context for new conversations.

### 6.3. Tool Use

The agent is capable of using a wide variety of tools to interact with the world. While the default workflow is a simple conversational loop, advanced workflows can leverage the following tools:

#### Built-in Capabilities

These features are integrated directly into the `TwinService` or prompt system:

- **Vision:** Uses a YOLOv8 or Moondream model to provide real-time descriptions of the webcam feed.
- **Expert Routing:** Dynamically routes queries to specialized expert models (e.g., Coding, Math) via `route_to_expert`.

#### Available Tools

The following tools are available in the codebase (`pipecatapp/tools/`):

- **Ansible (`ansible`)**: Runs Ansible playbooks to manage the cluster.
- **Autoresearch (`autoresearch`)**: Performs an iterative, autonomous code optimization loop.
- **Archivist (`archivist`)**: Performs deep research on the agent's long-term memory.
- **Claude Clone (`claude_clone`)**: A tool for interacting with a Claude-like model.
- **Code Runner (`code_runner`)**: Executes Python code in a secure, sandboxed environment.
- **Container Registry (`container_registry`)**: Search for container images and tags in the Docker Registry.
- **Council (`council`)**: Convenes a council of AI experts to deliberate on a query.
- **Dependency Scanner (`dependency_scanner`)**: Scans Python packages for vulnerabilities using the OSV database.
- **Desktop Control (`desktop_control`)**: Provides full control over the desktop environment (screenshots, mouse/keyboard).
- **Experiment (`experiment`)**: Orchestrates A/B testing or parallel experiments for code generation.
- **File Editor (`file_editor`)**: Reads, writes, and patches files in the codebase.
- **Final Answer (`final_answer`)**: A tool to provide a final answer to the user.
- **Git (`git`)**: Interacts with Git repositories.
- **Home Assistant (`ha`)**: Controls smart home devices via Home Assistant.
- **LLxprt Code (`llxprt_code`)**: A specialized tool for code-related tasks.
- **Master Control Program (`mcp`)**: Provides agent introspection and self-control.
- **Model Training as Code (`mtac`)**: Programmatically triggers and monitors containerized ML model fine-tuning loops.
- **Open Workers (`open_workers`)**: Manages and interacts with open worker agents.
- **OpenClaw (`openclaw`)**: Send messages via OpenClaw Gateway to various channels (WhatsApp, Telegram, etc.).
- **OpenCode (`opencode`)**: Interface for the OpenCode tool.
- **Orchestrator (`orchestrator`)**: Dispatches high-priority, complex jobs to the cluster.
- **Ouroboros (`ouroboros`)**: Manages and navigates the circular Ouroboros webring.
- **Planner (`planner`)**: Plans complex tasks and executes them.
- **Power (`power`)**: Controls the cluster's power management policies.
- **Project Mapper (`project_mapper`)**: Scans the codebase to generate a project structure map.
- **Prompt Improver (`prompt_improver`)**: A tool for improving prompts.
- **RAG (`rag`)**: Searches the project's documentation to answer questions.
- **Search (`search`)**: Search the codebase for text patterns or file names.
- **Set Operational Mode (`set_operational_mode`)**: Dynamic operational mode selector and behavioral guideline loader (via `SkillLibrary`).
- **Shell (`shell`)**: Executes shell commands (uses a persistent tmux session).
- **Smol Agent (`smol_agent_computer`)**: A tool for creating small, specialized agents.
- **Spec Loader (`spec_loader`)**: Clones external Git repositories (docs, specs) and ingests them into the agent's context.
- **SSH (`ssh`)**: Executes commands on remote machines.
- **Submit Solution (`submit_solution`)**: Allows a Worker Agent to submit a code solution or artifact to be parsed by the ExperimentTool/Judge.
- **Summarizer (`summarizer`)**: Summarizes conversation history.
- **Swarm (`swarm`)**: Spawns multiple worker agents to perform tasks in parallel.
- **Term Everything (`term_everything`)**: Provides a terminal interface for interacting with the system.
- **Ternlight (`ternlight`)**: Executes high-speed ternary embedding semantic lookups on documentation.
- **VR (`vr`)**: Tools for Virtual Reality interactions.
- **Web Browser (`web_browser`)**: Enables web navigation and content interaction.

> **Note on Implementation History:** Previous versions of the agent relied on a hardcoded "Router" agent with a static list of tools. The current system has evolved to a dynamic, workflow-driven architecture (`TwinService` + `WorkflowRunner`), enabling more complex and varied agent behaviors.

### 6.4. Mixture of Experts (MoE) Routing

The agent is designed to function as a "Mixture of Experts." The primary
`pipecat` agent acts as a router, classifying the user's query and routing it to
a specialized backend expert if appropriate.

- **How it Works:** The `TwinService` (or a `SimpleLLMNode` in the workflow)
  classifies the user's query. If it determines the query is best handled by a
  specialist (e.g., a 'coding' expert), it routes the request to that expert
  service via Consul.
- **Configuration:** Deploying these specialized experts is done using the
  `deploy_expert.yaml` Ansible playbook. For detailed instructions, see the
  [Advanced AI Service Deployment](#82-advanced-deploying-additional-ai-experts)
  section below.

### 6.5. Configuring Agent Personas

The personality and instructions for the main router agent are defined in `ansible/roles/pipecatapp/files/prompts/router.txt`. You can edit this file to customize the behavior of the main agent. Expert agents are configured via the `group_vars/models.yaml` file, where you can define the models they use.

## 7. Interacting with the Agent

There are two primary ways to interact with the conversational agent: the web interface and the Gemini CLI extension.

### 7.1. Web Interface

Navigate to the IP address of any node in your cluster on port 8000 (e.g., `http://192.168.1.101:8000`). The web UI provides real-time conversation logs, a request-approval interface, and the ability to save and load the agent's memory state.

### 7.2. Gemini CLI Extension

For command-line users, a Gemini CLI extension is provided to send messages directly to the agent.

#### 7.2.1. First-Time Setup

1. **Install the Gemini CLI:**

   ```bash
   npm install -g @google/gemini-cli
   ```

2. **Navigate to the extension directory:**

   ```bash
   cd pipecat-agent-extension
   ```

3. **Install dependencies and build the extension:**

   ```bash
   npm install
   npm run build
   ```

4. **Link the extension to your Gemini CLI installation:**

   ```bash
   gemini extensions link .
   ```

#### 7.2.2. Sending a Message

Once the extension is linked, you can use the custom `/pipecat:send` command to send a message to the agent:

```bash
gemini /pipecat:send "Your message here"
```

**Example:**

```bash
gemini /pipecat:send "Can you write a python script to list files in a directory?"
```

The agent will process this message as if you had typed it in the web UI.

### 7.3. Infrastructure Dashboards

In addition to the agent's interface, you can access the dashboards for the underlying infrastructure services.

#### 7.3.1. Consul UI (Service Mesh & KV Store)

- **URL:** `http://<node_ip>:8500`
- **Login:** Access requires the **SecretID** (management token).
- **Retrieving the Token:** Run this command on your controller node:

  ```bash
  sudo cat /etc/consul.d/management_token
  ```

#### 7.3.2. Nomad UI (Cluster Orchestration)

- **URL:** `http://<node_ip>:4646`

## 8. AI Service Deployment

The system is designed to be self-bootstrapping. The `bootstrap.sh` script (or the main `playbook.yaml`) handles the deployment of the core AI services on the primary control node. This includes a default instance of the `llama-expert` job and the `pipecat` voice agent.

### 8.1. Start, Restart, or "Heal" Your Core Services

If a job has been stopped, or you just want to verify that everything is running as it should be, you now use your new, lightweight playbook. It will skip all the system setup and only manage the Nomad jobs.

```bash
ansible-playbook playbooks/heal_cluster.yaml
```

If you make a change to a job file or need to restart the services from a clean state, it's best to purge the old jobs before running the start script again.

```bash
nomad job stop -purge llamacpp-rpc
nomad job stop -purge pipecat-app
```

### 8.2. Advanced: Deploying Additional AI Experts

The true power of this architecture is the ability to deploy multiple,
specialized AI experts that the main `pipecat` agent can route queries to. With
the new unified `llama-expert.nomad` job template, deploying a new expert is
handled through a dedicated Ansible playbook.

1. **Define a Model List for Your Expert:**
   First, open `group_vars/models.yaml` and create a new list of models for your expert. For example, to create a `creative-writing` expert, you could add:

   ```yaml
   creative_writing_models:
     - name: "phi-3-mini-instruct"
       # ... other model details
   ```

2. **Deploy the Expert with Ansible:**
   Use the `playbooks/deploy_expert.yaml` playbook to render the Nomad job with your custom parameters and launch it. You pass variables on the command line using the `-e` flag.

   - **Example: Deploying a `creative-writing` expert to the `creative` namespace:**

     ```bash
     ansible-playbook playbooks/deploy_expert.yaml \
     -e "job_name=creative-expert service_name=llama-api-creative namespace=creative model_list={{ creative_writing_models }} worker_count=2"
     ```

The `TwinService` in the `pipecatapp` will automatically discover any service
registered in Consul with the `llama-api-` prefix and make it available for
routing.

### 8.3. Distributed Split Inference

To support running large models on legacy hardware with limited RAM, the system supports **Split Inference**.

- **How it Works:** The `expert` job can be configured to offload computation to `rpc-server` providers running on worker nodes.
- **Configuration:** When deploying an expert, the system automatically discovers available `rpc-provider` services via Consul and passes them to the `llama-server` using the `--rpc` argument. This allows the model's layers to be split across multiple machines, aggregating their memory and compute power.

### 8.4. DwarfStar (ds4) Native Inference Engine

For high-throughput, low-latency execution of DeepSeek V4 models (Flash and PRO) on legacy CPU and GPU hardware, the cluster deploys the DwarfStar (`ds4`) inference engine natively.

- **How it Works:** Managed via a dedicated `ds4` Ansible role and Nomad templates (`ds4-server.nomad.j2`), it enables distributed GGUF model serving integrated into the Mixture of Experts namespace-isolated mesh.

## 9. Advanced System Features

### 9.1. Power Management

To optimize resource usage on legacy hardware, this project includes an intelligent power management system.

- **How it Works:** A Python service, `power_agent.py`, uses an eBPF program (`traffic_monitor.c`) to monitor network traffic to specific services at the kernel level with minimal overhead.
- **Sleep/Wake:** If a monitored service is idle for a configurable period, the power agent automatically stops the corresponding Nomad job. When new traffic is detected, the agent restarts the job.
- **Configuration:** The agent can configure this behavior using the `power.set_idle_threshold` tool.

### 9.2. Mission Control Web UI

This project includes a web-based dashboard for real-time display and debugging. To access it, navigate to the IP address of any node in your cluster on port 8000 (e.g., `http://192.168.1.101:8000`). The UI provides:

- Real-time conversation logs.
- A request-approval interface for sensitive tool actions.
- The ability to save and load the agent's memory state.
- **Instant Docs Tab:** Real-time semantic searching over project manuals powered by Node.js-based Ternlight microservice.
- **Ouroboros Webring Widget:** Visual navigation between peer cluster interfaces.

### 9.3. Btrfs Snapshot & OS Recovery

To protect node environments from deployment corruptions and accidental modifications, the cluster integrates Btrfs-level snapshot backups.

- **How it Works:** The `btrfs_snapshot` role takes automated snapshots of critical folders (such as `/opt/pipecatapp`, `/etc/consul.d`, `/etc/nomad.d`) prior to running major playbooks.
- **Recovery:** In case of emergency or system failure, the `recover_os.py` script executes rsync/rollback routines from the read-only pre-deployment snapshots to restore system state instantly.

## 10. Security & Authentication

### 10.1. Secret Management with SOPS

The cluster supports managing encrypted secrets (like API keys, database passwords) directly within the Git repository using [SOPS](https://github.com/getsops/sops) and `age` encryption.
Ansible automatically decrypts variables from `*.sops.yaml` files during playbook runs, ensuring that sensitive data is secure at rest while enabling GitOps workflows.

1. **Setup Age Key:**

   ```bash
   age-keygen -o ~/.config/sops/age/keys.txt
   ```

2. **Update SOPS Config:**
   Update `.sops.yaml` at the root of the project to include the public key generated above.
3. **Manage Secrets:**
   Create encrypted variable files in `group_vars/` or `host_vars/` (e.g. `group_vars/secrets.sops.yaml`).

   ```bash
   sops group_vars/secrets.sops.yaml
   ```

### 10.2. TPM-Backed SSH Identity

The Pipecat cluster utilizes a Trusted Platform Module (TPM) to provide a unique, immutable identity for each node.
Instead of storing traditional SSH private keys (`id_rsa`) in plaintext on the filesystem, the `tpm_ssh` Ansible role generates an SSH key and securely seals it inside the physical TPM chip.

- **Security Guarantee:** The private key cannot be exfiltrated. Even if an attacker gains filesystem access, the key cannot be copied off the machine.
- **Headless Agent Operations:** To support automated deployment and agentic workflows, the system automatically spawns a headless `tpm-ssh-agent` systemd service. It unlocks the TPM key on boot using a securely stored, randomly generated PIN (located at `/etc/tpm_ssh_pins` with `0600` root-only access), and provides a persistent `SSH_AUTH_SOCK`.

### 10.3. Hardware Key Tailscale Enrollment

The cluster employs an Identity-Based Debugging flow to manage the dynamic Tailscale (Headscale) mesh network, separating automated machine identities from human administrative access.

Rather than distributing static Tailscale Auth Keys, human operators must use a hardware security key (e.g., YubiKey) to enroll their external machines into the cluster. This relies on an SSH challenge to the controller node.

- **Automated Enrollment:** Execute the `scripts/enroll-admin.sh` helper script on your external machine.
- **How it Works:** The script triggers an SSH challenge to the controller node. Upon successful physical verification (tapping your hardware key), the controller generates a temporary, single-use pre-auth key valid for 1 hour. Your machine then automatically uses this key to join the `headscale.local.mesh` Tailnet over HTTPS (routed via Traefik).

### 10.4. Offline Consul Key Distribution

To eliminate the dependency on external services (such as GitHub) for fetching `authorized_keys`, the cluster implements a purely offline key distribution model using the Consul Key-Value (KV) store.

- **Node-to-Node Access:** When a node initializes its TPM identity, it automatically publishes its public key to Consul (`http://127.0.0.1:8500/v1/kv/ssh-keys/<hostname>`).
- **Idempotent Synchronization:** A cron job on all nodes runs `/usr/local/bin/update-ssh-authorized-keys.sh` every 5 minutes. This script fetches all public keys from the Consul KV and idempotently updates the local `~/.ssh/authorized_keys` file.
- **Human Fallback / Recovery:** If a node's TPM fails or is wiped, you can restore access by injecting your personal human SSH public key into the Consul KV. The synchronization script will automatically append your key to the cluster's authorized nodes, allowing you to log in and re-provision the failed node.

## 11. Testing and Verification

- **Check Cluster Status:** `nomad node status`
- **Check Job Status:** `nomad job status`
- **View Logs:** `nomad alloc logs <allocation_id>` or use the Mission Control Web UI.

### Cluster Health Check

A dedicated health check job exists to verify the status of all running LLM experts. This provides a quick way to ensure the entire cluster is operational.

- **Run the check:** `ansible-playbook playbooks/run_health_check.yaml`
- **View results:** `nomad job logs health-check`
- **Manual Test Scripts:** A set of scripts for manual testing of individual components is available in the `tests/scripts/` directory.

### 10.1. Code Quality and Linting

This project uses a suite of linters to ensure code quality and consistency. For detailed instructions on how to install the development dependencies and run the checks, please see the **[Linting Documentation](scripts/README.md)**.

To run all linters, use the following command:

```bash
npm run lint
```

## 12. Performance Tuning & Service Selection

- **Model Selection:** The `llama-expert.nomad` job is configured via Ansible variables in `group_vars/models.yaml`. You can define different model lists for different experts.
- **Network:** Wired gigabit ethernet is strongly recommended over Wi-Fi for reduced latency.
- **VAD Tuning:** The `RealtimeSTT` sensitivity can be tuned in `app.py` for better performance in noisy environments.
- **STT/TTS Service Selection:** You can choose which Speech-to-Text and Text-to-Speech services to use by setting environment variables in the `pipecatapp.nomad` job file.

## 13. Benchmarking

This project includes two types of benchmarks.

### 12.1. Real-Time Latency Benchmark

Measures the end-to-end latency of a live conversation. Enable it by setting `BENCHMARK_MODE = "true"` in the `env` section of the `pipecatapp.nomad` job file. Results are printed to the job logs.

### 12.2. Standardized Performance Benchmark

Uses `llama-bench` to measure the raw inference speed (tokens/sec) of the deployed LLM backend. Run the `benchmark.nomad` job to test the performance of the default model.

```bash
nomad job run /opt/nomad/jobs/benchmark.nomad
```

View results in the job logs: `nomad job logs llama-benchmark`

## 14. Advanced Development: Prompt Evolution

For advanced users, this project includes a workflow for automatically improving the agent's core prompt using evolutionary algorithms. See `prompt_engineering/PROMPT_ENGINEERING.md` for details.

## 15. Project Roadmap

This section outlines the major feature enhancements and maintenance tasks planned for the future.

- [x] **Implement Graceful LLM Failover:** Enhance the `llama-expert.nomad` job to include a final, lightweight fallback model to ensure the expert service always starts with a basic capability.
- **Re-evaluate Consul Connect Service Mesh:** Once the core system is stable, create a new feature branch to attempt to re-enable `sidecar_service` in the Nomad job files and document the process and performance overhead.
- **Add Pre-flight System Health Checks:** Create a new Ansible role to perform non-destructive checks (filesystem writability, disk space, network connection) at the beginning of the main playbook.
- **Investigate Advanced Power Management:** Research and prototype a more advanced power management system using Wake-on-LAN, triggered by the `power_agent.py`.
- **Security Hardening:**
  - Remove passwordless sudo and require a password for the `target_user`.
  - Audit all services to ensure they run as dedicated, non-privileged users.
- [x] **Monitoring and Observability:** Deploy a monitoring stack like Prometheus and Grafana to collect and visualize metrics from Nomad, Consul, and the application itself.
- **Web UI/UX Improvements:**
  - [x] Replace ASCII art with a more dynamic animated character.
  - [x] Add a "Clear Terminal" button to the UI.
  - Improve the status display to be more readable than a raw JSON dump.
- **Bolster Automated Testing:**
  - Implement Ansible Molecule tests for critical roles.
  - Expand end-to-end tests in `e2e-tests.yaml` to verify core agent functions.
  - Increase unit test coverage for Python tools.

## 16. Troubleshooting

For solutions to common issues, such as failing Nomad service checks or deployment errors, please refer to the **[Troubleshooting Guide](docs/manual/TROUBLESHOOTING.md)**.

## 17. License

This project is licensed under the [GNU General Public License v3.0](LICENSE).

## 18. Deployment Options

The project supports a **Hybrid / Cluster-Native architecture**, which means it can be deployed in different configurations depending on the hardware available. It employs a **"Brain vs. Body" topology inversion** to maximize resource utilization:

1. **Monolith Mode** (Tier: `mid`):
   Runs all tools, inference (LLM), and core logic on a single node. Ideal for a standalone server with adequate resources.
2. **Distributed Mode** (Tier: `edge`, `core`):
   Distributes the workload across a cluster using Consul for service discovery.
   - **Core Nodes (The Brain)**: High-memory machines (like Strix Halo APUs) act as control nodes and primary inference tiers. Inference is memory-bound, so compute must be concentrated where memory exists.
   - **Edge Nodes (The Body/Fleet)**: Legacy, low-resource machines (e.g., Core 2 Duo / 8GB RAM) run parallel and low-memory tasks. They act as sensors, storage (IPFS), build/CI compilers, and control plane daemons (Nomad, Consul). They do *not* run heavy inference.

### APU Memory Guardrails

When deploying to unified memory APUs (such as the 64GB Strix Halo):

- **Always leave a ~15-25GB buffer unclaimed.** The APU's "VRAM" is system DDR5. If torch/ROCm or `llama.cpp` are allowed to fill the entire pool, it will starve the OS and agent into `zram` thrash, leading to OOM-kills.
- Cap memory usage via `--ctx-size` in inference engines and use `cgroup` memory caps in Nomad job specs.

### How to set `node_tier` in Ansible inventory

You can specify the tier of a node by setting the `node_tier` variable in your Ansible inventory file.

Example `inventory.yaml`:

```yaml
all:
  children:
    controllers:
      hosts:
        controller1:
          ansible_host: 192.168.1.100
          node_tier: core
    workers:
      hosts:
        worker1:
          ansible_host: 192.168.1.101
          node_tier: edge
        worker2:
          ansible_host: 192.168.1.102
          node_tier: mid
```

Alternatively, if you're using `bootstrap.sh`, you can specify the tier via the command line:

```bash
./bootstrap.sh --tier [edge|mid|core]
```

## Storage Architecture & Hardware Agnosticism

The cluster maintains hardware agnosticism by utilizing a distributed file system (`unified_fs_mount_point`) as the primary shared volume across all nodes, rather than relying on host-specific local storage configurations like RAID-5.
This guarantees seamless high availability (HA) for persistent state.

### IPFS and the Filestore Optimization

To optimize SSD usage and prevent unnecessary duplication of multi-gigabyte machine learning models, the IPFS daemon (`kubo`) is configured with the experimental `FilestoreEnabled` setting.

- Large static assets (LLMs, TTS/STT models, etc.) are seeded into the cluster using the `ipfs add --nocopy` flag.
- This instructs IPFS to store only the cryptographic hashes and metadata, while referencing the raw byte data directly from the distributed mount.
- **Note on Ephemeral Files:** Ephemeral items, such as temporary Docker `.tar` images that are immediately deleted post-load, **must not** use `--nocopy`. Using `--nocopy` on files that will be deleted corrupts the IPFS datastore by breaking the underlying file references.

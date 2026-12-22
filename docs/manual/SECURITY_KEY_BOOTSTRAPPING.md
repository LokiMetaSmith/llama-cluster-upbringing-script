# Security Key Bootstrapping and Cluster Access

This document details the hybrid architecture for incorporating FIDO/FIDO2 hardware security keys into the cluster provisioning and access workflow. It provides robust security for both interactive human administrators and automated, machine-to-machine interactions.

## Table of Contents

- [1. Overview](#1-overview)
- [2. Human Access: OIDC & FIDO2 Enforcement](#2-human-access-oidc--fido2-enforcement)
  - [2.1. Headscale (Tailnet) Enrollment](#21-headscale-tailnet-enrollment)
  - [2.2. Consul ACL Authentication](#22-consul-acl-authentication)
- [3. Machine-to-Machine: Automated Bootstrapping](#3-machine-to-machine-automated-bootstrapping)
  - [3.1. Headscale Pre-Auth Keys](#31-headscale-pre-auth-keys)
  - [3.2. Consul ACL Tokens](#32-consul-acl-tokens)
- [4. Direct Node Access: Declarative SSH Keys](#4-direct-node-access-declarative-ssh-keys)

---

## 1. Overview

The cluster utilizes two distinct authentication flows depending on the context:

1. **Human/Interactive Flow:** Leverages OpenID Connect (OIDC) through Authentik, mandating the use of physical FIDO2 keys (like YubiKeys or Google Titan keys) via WebAuthn for enrolling user devices onto the Tailnet or accessing management interfaces like Consul.
2. **Machine/Automated Flow:** Relies on robust, securely generated tokens (Headscale Pre-Auth keys, Consul ACL tokens) stored in Ansible Vault to completely bypass human interaction during bare-metal provisioning and Nomad job deployments.

---

## 2. Human Access: OIDC & FIDO2 Enforcement

For administrators and developers, services are integrated with Authentik via OIDC. Authentik is configured to enforce multi-factor authentication (MFA) utilizing FIDO2/WebAuthn.

This provides three layers of identity and access management for humans:

1. **SSO and Authorization Injection:** Authentik seamlessly injects authorization headers, preventing the need to manually enter application API keys.
2. **FIDO2 Hardware Key Registration:** Users can independently register and provision new FIDO2 security keys through the internal Authentik user portal.
3. **Fallback Authentication:** In the event a hardware key is lost or unavailable, users can securely fall back to an Authentik-managed password paired with TOTP.

### 2.1. Headscale (Tailnet) Enrollment

When a user attempts to join a new device to the cluster mesh network:

1. The user runs `tailscale up --login-server=https://headscale.local.mesh`.
2. Tailscale generates an interactive authentication link.
3. The user visits the link, which redirects them to Authentik (via OIDC).
4. The user authenticates with their credentials and taps their physical FIDO2 key.
5. Upon successful WebAuthn verification, Headscale registers the node and it joins the overlay network.

### 2.2. Consul ACL Authentication

Consul's ACL system is configured with an OIDC Auth Method mapping back to Authentik:

1. Accessing the Consul UI or requesting a CLI token using `consul login -type=oidc` triggers an OIDC flow.
2. The user is redirected to Authentik, where they must authenticate and provide physical presence via their FIDO2 key.
3. Consul grants a time-bound ACL token based on the user's mapped roles in Authentik.

### 2.3. Internal Web Services (Traefik ForwardAuth)

Internal application UIs (such as the Pipecat App, Nanochat, OpenGist, and Paperless) do not expose their own authentication barriers. Instead, they are protected at the mesh edge via a **Traefik ForwardAuth** middleware constraint.

1. A user navigates to an internal service (e.g., `https://pipecatapp.local.mesh`).
2. The Traefik reverse proxy intercepts the request and forwards it to the Authentik outpost.
3. Authentik challenges the user (FIDO2 tap).
4. Upon success, Authentik redirects the traffic back to the destination service, injecting identity headers (`X-authentik-username`, etc.) to facilitate zero-touch application access.

---

## 3. Machine-to-Machine: Automated Bootstrapping

Physical key taps are impossible during automated provisioning (e.g., PXE booting a new worker node). The system uses pre-generated, strict credentials managed by Ansible to ensure security without human intervention.

### 3.1. Headscale Pre-Auth Keys

During the `tailscale` Ansible role execution, new nodes must join the mesh network to establish the `cluster_ip`.

- **Mechanism:** Headscale pre-auth keys are generated (e.g., via the Headscale CLI on a controller node) and stored securely (ideally within Ansible Vault).
- **Execution:** The provisioning playbook executes `tailscale up --authkey <PRE_AUTH_KEY>`, silently authenticating the machine and joining it to the tailnet without triggering the OIDC flow.
- **Security:** These keys are typically ephemeral, scoped to specific namespaces, and heavily restricted in lifespan.

### 3.2. Consul ACL Tokens

Similarly, Nomad jobs and automated scripts require communication with the Consul service mesh.

- **Mechanism:** The initial Consul bootstrap process generates a master token. This token is used programmatically to create scoped, role-specific ACL tokens for internal infrastructure traffic.
- **Execution:** These specific tokens are injected into Nomad job definitions and systemd unit files via Ansible templates.
- **Security:** This isolates machine traffic from the human OIDC flow, ensuring the cluster can self-heal and orchestrate jobs without requiring manual FIDO2 validation for internal actions.

---

## 4. Direct Node Access: Declarative SSH Keys

While Tailscale provides the secure overlay, direct SSH access to nodes is governed declaratively via Ansible. This includes support for FIDO2-backed OpenSSH keys.

1. Administrators generate a FIDO2 SSH key locally: `ssh-keygen -t ed25519-sk`.
2. The resulting public key string (e.g., `sk-ssh-ed25519@openssh.com AAAA...`) is added to the `fido_ssh_keys` list in `group_vars/all.yaml`.
3. The `common-tools` Ansible role ensures that any defined FIDO keys are appended to the `authorized_keys` file for the primary `target_user` on every node, allowing hardware-backed SSH authentication.

## 5. Bootstrapping and Migration Tooling

### 5.1. Comprehensive Cluster Credential Extraction

To provision nodes that join the cluster automatically without human interaction or TLS bypasses, use [`scripts/extract_cluster_keys.sh`](../../scripts/extract_cluster_keys.sh). This extracts the full cryptographic chain and authentication tokens:

```bash
# Run on controller or remote operator machine
./scripts/extract_cluster_keys.sh --output /path/to/staging_dir
```

**Credential Bundle Schema:**
- `mesh_auth_key`: Reusable Headscale pre-auth key for WireGuard mesh enrollment (`0600`).
- `headscale_url`: Target Headscale endpoint (`0644`).
- `controller_ip`: Primary controller LAN IP (`0644`).
- `nomad_ca.pem`: Cluster Nomad Root CA (`0644`).
- `nomad_node.cert.pem` / `key`: Mutual TLS node daemon certificates (`0644` / `0600`).
- `nomad_cli.cert.pem` / `key`: Administrative CLI certificates (`0644` / `0600`).
- `consul_ca.pem`: Cluster Consul Root CA (`0644`).
- `consul_token`: Scoped Consul ACL management/bootstrap token (`0600`).
- `authorized_keys`: Operator SSH public keys (`0600`).

### 5.2. USB Keychain Imprinting & ISO Burning

Once the bundle is extracted, write it to installation media using either:
1. **Removable USB Partition (`--inject`)**:
   `cd os-image && sudo ./build_iso.sh --flash --inject /path/to/staging_dir`
2. **Pre-Bundled ISO (`--keys-bundle`)**:
   `cd os-image && sudo ./build_iso.sh --keys-bundle /path/to/staging_dir`

During initial boot, [`00-usb-imprint.sh`](../../initial-setup/modules/00-usb-imprint.sh) mounts the credentials, synchronizes the hardware clock with `chrony`, installs the Root CAs into `/usr/local/share/ca-certificates/`, connects to Tailscale, and starts Consul & Nomad.

### 5.3. USB Bootstrap Key Revocation

Because the USB key is a physical fallback, it represents a risk if lost or stolen. You can instantly revoke the `tag:usb-bootstrap` key using the provided revocation script:

Run `scripts/revoke_usb_key.sh` to:
1. Connect to the controller node.
2. Locate the specific pre-auth key with the `tag:usb-bootstrap` tag.
3. Automatically expire it to instantly revoke access to any future nodes trying to use the physical backup.

### 5.3. Migrating FIDO Keys

If you need to rotate or upgrade your hardware security key, you must update the cluster's declarative state and ensure you do not lose SSH access during the transition.

Run `scripts/migrate_fido_keys.sh` to:
1. Remove your old FIDO public key and append the new key to `group_vars/all.yaml`.
2. Push the new key directly to the Consul KV store (e.g., `ssh-keys/admin-fido`).
3. The cluster's built-in synchronization cron job will detect the new key in Consul and distribute it to all node `authorized_keys` files within 5 minutes, ensuring immediate access without requiring a full Ansible playbook run.

### 5.4. Multi-Swarm Physical-Key Enrollment Gate (RAMOS)

A single generic, swarm-agnostic console-only RAMOS image can serve multiple independent swarms on the same LAN without baking secrets into the PXE image or risking "first DHCP/PXE responder wins" cross-enrollment:

1. **Read-only audit runs at boot (`ramos-audit.service`):** Executes `node-audit-report` and `ramos-enroll-gate`, updating the `tty1` status banner via `ramos-status`.
2. **No physical key / no `CONFIGS` bundle (`MANUAL_REQUIRED`):** The node refuses to auto-install or auto-join either swarm. It displays its IP, MAC, and host state on `tty1` and waits for manual provisioning by a human (console keyboard/mouse) or an agent over SSH.
3. **Physical key + encrypted bundle (`ENROLL`):** `imprint_usb_keychain.sh` embeds `swarm_id` into the credential bundle before encrypting it as `keychain_bundle.tar.gz.fido2.enc`. During enrollment, `00-usb-imprint.sh` decrypts the bundle exclusively into **tmpfs** (`/run/cluster_keys`, mode `0700`) — using a GPG YubiKey/smartcard when present or an interactive TTY passphrase fallback — and removes the tmpfs directory immediately on exit.
4. **Swarm-identity binding (`MISMATCH`):** If `/etc/pipecat_swarm_id` already exists on the target node and differs from the bundle's `swarm_id`, enrollment **fails closed** with a red error banner on `tty1` rather than silently moving the node to another swarm.

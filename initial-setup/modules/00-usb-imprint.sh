#!/bin/bash
# ==============================================================================
# 00-usb-imprint.sh - Cluster Credential & Keychain Auto-Enrollment Module
# ==============================================================================
# Checks for cluster credentials either pre-bundled in /opt/cluster_keys or
# located on a FAT32 USB partition labeled 'CONFIGS'.
# Automatically imports mTLS certificates, enrolls in Tailscale/Headscale mesh,
# installs operator SSH keys, and configures Consul & Nomad clients.
# ==============================================================================

echo "[INFO] Checking for Cluster Credential Imprints & Keychains..."

# Ensure clock sync is stepped immediately to avoid TLS / GPG expiration issues
if command -v chronyc &>/dev/null; then
    echo "[INFO] Stepping system clock via Chrony..."
    chronyc makestep 2>/dev/null || true
fi

SOURCE_DIR=""
MNT_DIR=""
DECRYPT_DIR=""

cleanup_imprint_tmp() {
    if [ -n "$DECRYPT_DIR" ] && [ -d "$DECRYPT_DIR" ]; then
        rm -rf "$DECRYPT_DIR"
    fi
    if [ -n "$MNT_DIR" ] && [ -d "$MNT_DIR" ]; then
        if mountpoint -q "$MNT_DIR" 2>/dev/null; then
            umount "$MNT_DIR" 2>/dev/null || true
        fi
        rm -rf "$MNT_DIR"
    fi
}
trap cleanup_imprint_tmp EXIT

# 1. Check for pre-bundled ISO keys
if [ -d "/opt/cluster_keys" ] && { [ -f "/opt/cluster_keys/mesh_auth_key" ] || [ -f "/opt/cluster_keys/keychain_bundle.tar.gz.fido2.enc" ]; }; then
    echo "[INFO] Found pre-bundled credentials in /opt/cluster_keys"
    SOURCE_DIR="/opt/cluster_keys"
fi

# 2. Check for USB CONFIGS partition
if [ -z "$SOURCE_DIR" ]; then
    CONFIGS_PART=$(blkid -L CONFIGS 2>/dev/null || true)
    if [ -n "$CONFIGS_PART" ]; then
        echo "[INFO] Found CONFIGS partition at $CONFIGS_PART"
        MNT_DIR=$(mktemp -d)
        if mount "$CONFIGS_PART" "$MNT_DIR" 2>/dev/null; then
            echo "[INFO] Mounted CONFIGS partition at $MNT_DIR"
            SOURCE_DIR="$MNT_DIR"
        else
            echo "[WARN] Failed to mount CONFIGS partition."
        fi
    fi
fi

# 2b. If the source contains an encrypted hardware-key bundle, decrypt it ONLY
# into tmpfs (/run/cluster_keys, 0700). Never write plaintext keys back to USB.
if [ -n "$SOURCE_DIR" ] && [ -f "$SOURCE_DIR/keychain_bundle.tar.gz.fido2.enc" ]; then
    ENC_BUNDLE="$SOURCE_DIR/keychain_bundle.tar.gz.fido2.enc"
    echo "[INFO] Encrypted credential bundle detected: $ENC_BUNDLE"
    if [ -d /run ]; then
        DECRYPT_DIR="/run/cluster_keys"
        rm -rf "$DECRYPT_DIR"
        mkdir -p "$DECRYPT_DIR"
    else
        DECRYPT_DIR=$(mktemp -d)
    fi
    chmod 700 "$DECRYPT_DIR"
    BUNDLE_TAR="${DECRYPT_DIR}/keychain_bundle.tar.gz"
    DECRYPTED=false

    if command -v gpg &>/dev/null && gpg --card-status &>/dev/null 2>&1; then
        echo "[INFO] Decrypting bundle with GPG hardware key (touch may be required)..."
        if gpg --decrypt --batch --yes --output "$BUNDLE_TAR" "$ENC_BUNDLE"; then
            DECRYPTED=true
        fi
    elif [ -t 0 ] && command -v openssl &>/dev/null; then
        echo "[INFO] Interactive TTY detected; prompting for break-glass bundle passphrase..."
        if openssl enc -d -aes-256-cbc -pbkdf2 -in "$ENC_BUNDLE" -out "$BUNDLE_TAR"; then
            DECRYPTED=true
        fi
    fi

    if [ "$DECRYPTED" != "true" ] || [ ! -s "$BUNDLE_TAR" ]; then
        echo "[WARN] Could not unlock encrypted bundle (no hardware key/TTY). Failing closed to manual provisioning."
        SOURCE_DIR=""
    else
        tar -xzf "$BUNDLE_TAR" -C "$DECRYPT_DIR"
        rm -f "$BUNDLE_TAR"
        SOURCE_DIR="$DECRYPT_DIR"
    fi
fi

if [ -n "$SOURCE_DIR" ]; then
    # Enforce swarm_id binding: never cross-enroll an already-bound node into a different swarm.
    if [ -f "$SOURCE_DIR/swarm_id" ]; then
        BUNDLE_SWARM_ID=$(tr -d ' \n\r' < "$SOURCE_DIR/swarm_id")
        if [ -f /etc/pipecat_swarm_id ]; then
            EXISTING_SWARM_ID=$(tr -d ' \n\r' < /etc/pipecat_swarm_id)
            if [ -n "$EXISTING_SWARM_ID" ] && [ -n "$BUNDLE_SWARM_ID" ] && [ "$EXISTING_SWARM_ID" != "$BUNDLE_SWARM_ID" ]; then
                echo "[ERROR] Swarm ID mismatch: node=${EXISTING_SWARM_ID} bundle=${BUNDLE_SWARM_ID}. Refusing to cross-enroll." >&2
                exit 1
            fi
        fi
        if [ -n "$BUNDLE_SWARM_ID" ]; then
            printf '%s\n' "$BUNDLE_SWARM_ID" > /etc/pipecat_swarm_id
            chmod 644 /etc/pipecat_swarm_id
            echo "[INFO] Bound node to swarm_id: ${BUNDLE_SWARM_ID}"
        fi
    fi

    echo "[INFO] Importing cluster credentials from $SOURCE_DIR..."

    # 1. Controller IP & Headscale Endpoint
    if [ -f "$SOURCE_DIR/controller_ip" ]; then
        CONTROLLER_IP=$(cat "$SOURCE_DIR/controller_ip" | tr -d ' \n\r')
        if [ -n "$CONTROLLER_IP" ]; then
            echo "[INFO] Found Controller IP: $CONTROLLER_IP"
            echo "$CONTROLLER_IP" > /etc/pipecat_controller_ip
            if [ -f "$CONFIG_FILE" ]; then
                if grep -q "^CONTROL_NODE_IP=" "$CONFIG_FILE"; then
                    sed -i "s/^CONTROL_NODE_IP=.*/CONTROL_NODE_IP=\"$CONTROLLER_IP\"/" "$CONFIG_FILE"
                else
                    echo "CONTROL_NODE_IP=\"$CONTROLLER_IP\"" >> "$CONFIG_FILE"
                fi
            fi
            export CONTROL_NODE_IP="$CONTROLLER_IP"
        fi
    fi

    # 2. Authorized SSH Public Keys
    USER_HOME="/home/${USERNAME:-pipecatapp}"
    SSH_DIR="$USER_HOME/.ssh"
    mkdir -p "$SSH_DIR"
    chmod 700 "$SSH_DIR"

    if [ -f "$SOURCE_DIR/authorized_keys" ]; then
        echo "[INFO] Applying authorized SSH keys..."
        cat "$SOURCE_DIR/authorized_keys" >> "$SSH_DIR/authorized_keys"
    fi
    if [ -f "$SOURCE_DIR/fido_authorized_keys" ]; then
        echo "[INFO] Applying FIDO SSH keys..."
        cat "$SOURCE_DIR/fido_authorized_keys" >> "$SSH_DIR/authorized_keys"
    fi

    if [ -f "$SSH_DIR/authorized_keys" ]; then
        sort -u "$SSH_DIR/authorized_keys" -o "$SSH_DIR/authorized_keys"
        chown -R "${USERNAME:-pipecatapp}:${USERNAME:-pipecatapp}" "$SSH_DIR"
        chmod 600 "$SSH_DIR/authorized_keys"
        echo "[INFO] Configured SSH keys for ${USERNAME:-pipecatapp}."
    fi

    # 3. Headscale Auth Key & Mesh Joining
    if [ -f "$SOURCE_DIR/mesh_auth_key" ]; then
        echo "[INFO] Found Headscale Auth Key."
        cp "$SOURCE_DIR/mesh_auth_key" /etc/pipecat_mesh_auth_key
        chmod 600 /etc/pipecat_mesh_auth_key

        HEADSCALE_URL="https://headscale.local.mesh"
        if [ -f "$SOURCE_DIR/headscale_url" ]; then
            HEADSCALE_URL=$(cat "$SOURCE_DIR/headscale_url" | tr -d ' \n\r')
            cp "$SOURCE_DIR/headscale_url" /etc/pipecat_headscale_url
            chmod 600 /etc/pipecat_headscale_url
        fi

        if command -v tailscale &>/dev/null; then
            echo "[INFO] Activating Tailscale mesh connection to ${HEADSCALE_URL}..."
            tailscale up --login-server="${HEADSCALE_URL}" --authkey="$(cat /etc/pipecat_mesh_auth_key)" --accept-routes --reset || true
        else
            echo "[INFO] Tailscale not yet installed. Auth key staged at /etc/pipecat_mesh_auth_key for bootstrap."
        fi
    fi

    # 4. Nomad Mutual TLS Certificates & Trust Store
    if [ -f "$SOURCE_DIR/nomad_ca.pem" ]; then
        echo "[INFO] Installing Nomad mTLS certificates..."
        mkdir -p /etc/nomad.d/tls /usr/local/share/ca-certificates
        cp "$SOURCE_DIR/nomad_ca.pem" /etc/nomad.d/tls/ca.pem
        chmod 644 /etc/nomad.d/tls/ca.pem

        cp "$SOURCE_DIR/nomad_ca.pem" /usr/local/share/ca-certificates/nomad-ca.crt
        update-ca-certificates >/dev/null 2>&1 || true

        if [ -f "$SOURCE_DIR/nomad_cli.cert.pem" ]; then
            cp "$SOURCE_DIR/nomad_cli.cert.pem" /etc/nomad.d/tls/cli.cert.pem
            chmod 644 /etc/nomad.d/tls/cli.cert.pem
        fi
        if [ -f "$SOURCE_DIR/nomad_cli.key.pem" ]; then
            cp "$SOURCE_DIR/nomad_cli.key.pem" /etc/nomad.d/tls/cli.key.pem
            chmod 640 /etc/nomad.d/tls/cli.key.pem
        fi
        if [ -f "$SOURCE_DIR/nomad_node.cert.pem" ]; then
            cp "$SOURCE_DIR/nomad_node.cert.pem" /etc/nomad.d/tls/cert.pem
            chmod 644 /etc/nomad.d/tls/cert.pem
        fi
        if [ -f "$SOURCE_DIR/nomad_node.key.pem" ]; then
            cp "$SOURCE_DIR/nomad_node.key.pem" /etc/nomad.d/tls/key.pem
            chmod 600 /etc/nomad.d/tls/key.pem
        fi

        # Install profile environment
        cat > /etc/profile.d/nomad.sh << 'EOF'
#!/bin/sh
export NOMAD_ADDR="${NOMAD_ADDR:-https://100.64.0.1:4646}"
export NOMAD_CACERT="/etc/nomad.d/tls/ca.pem"
export NOMAD_CLIENT_CERT="/etc/nomad.d/tls/cli.cert.pem"
export NOMAD_CLIENT_KEY="/etc/nomad.d/tls/cli.key.pem"
EOF
        chmod +x /etc/profile.d/nomad.sh
        echo "[INFO] Nomad mTLS credentials and CLI profile installed."
    fi

    # 5. Consul Root CA & ACL Token
    if [ -f "$SOURCE_DIR/consul_ca.pem" ]; then
        echo "[INFO] Installing Consul CA..."
        mkdir -p /etc/consul.d
        cp "$SOURCE_DIR/consul_ca.pem" /etc/consul.d/ca.pem
        chmod 644 /etc/consul.d/ca.pem

        cp "$SOURCE_DIR/consul_ca.pem" /usr/local/share/ca-certificates/consul-ca.crt
        update-ca-certificates >/dev/null 2>&1 || true
    fi

    if [ -f "$SOURCE_DIR/consul_token" ]; then
        echo "[INFO] Staging Consul ACL token..."
        mkdir -p /etc/consul.d
        echo "CONSUL_HTTP_TOKEN=$(cat "$SOURCE_DIR/consul_token" | tr -d ' \n\r')" > /etc/consul.d/consul.env
        chmod 600 /etc/consul.d/consul.env
    fi

    # Cleanup tmpfs decrypted bundle and unmount USB if mounted
    cleanup_imprint_tmp

    echo "[INFO] Credential auto-enrollment completed successfully."
else
    echo "[INFO] No cluster credential bundle or CONFIGS partition found. Proceeding with standard setup."
fi

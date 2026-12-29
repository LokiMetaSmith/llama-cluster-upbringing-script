#!/bin/bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_DIR="${HOME}/.config/systemd/user"
mkdir -p "$UNIT_DIR"

cat > "${UNIT_DIR}/pipecat-companion.service" <<EOF
[Unit]
Description=Pipecat Household & Dev Partner Companion Cycle
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=${REPO_ROOT}
ExecStart=${REPO_ROOT}/.venv/bin/python ${REPO_ROOT}/scripts/pipecat_companion_daemon.py --once
EOF

cat > "${UNIT_DIR}/pipecat-companion.timer" <<EOF
[Unit]
Description=Periodic Pipecat Companion Sync & Observation

[Timer]
OnBootSec=2min
OnUnitActiveSec=10min
Persistent=true

[Install]
WantedBy=timers.target
EOF

cat > "${UNIT_DIR}/pipecat-vault-fuse.service" <<EOF
[Unit]
Description=HouseholdVault Multi-View FUSE Mount (Optional)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=${REPO_ROOT}
ExecStartPre=/bin/mkdir -p %h/HouseholdVault/mnt
ExecStart=${REPO_ROOT}/.venv/bin/python -c "from pipecatapp.household_vault_fuse import mount_household_fuse; mount_household_fuse('%h/HouseholdVault/mnt')"
ExecStopPost=-/usr/bin/fusermount3 -u %h/HouseholdVault/mnt
Restart=on-failure

[Install]
WantedBy=default.target
EOF

if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload || true
    systemctl --user enable --now pipecat-companion.timer || true
    systemctl --user status pipecat-companion.timer --no-pager || true
fi
echo "✅ Installed systemd --user units in ${UNIT_DIR}"

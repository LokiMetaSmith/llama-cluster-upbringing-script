#!/usr/bin/env bash
#
# Swarm KVM - Pre-Flight Checklist
#
# Run this before flashing ESP32 or deploying to production.
# Validates all components, dependencies, and configuration.

set -euo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

pass() { echo -e "${GREEN}✅${NC} $1"; }
fail() { echo -e "${RED}❌${NC} $1"; exit 1; }
warn() { echo -e "${YELLOW}⚠️${NC}  $1"; }
info() { echo -e "${YELLOW}ℹ️${NC}  $1"; }

echo "========================================"
echo "Swarm KVM Pre-Flight Checklist"
echo "========================================"
echo ""

# 1. Python environment
echo "1. Python Environment"
if command -v python3 &> /dev/null; then
    PY_VERSION=$(python3 --version 2>&1 | cut -d' ' -f2)
    pass "Python 3 available: $PY_VERSION"
else
    fail "Python 3 not found"
fi

if [ -f ".venv/bin/python" ]; then
    pass "Virtual environment found: .venv/"
    source .venv/bin/activate
else
    warn "No .venv/ found; using system Python"
fi

# 2. Dependencies
echo ""
echo "2. Python Dependencies"
DEPS=("fastapi" "uvicorn" "httpx" "paho.mqtt.client" "mcp")
for dep in "${DEPS[@]}"; do
    if python3 -c "import $dep" 2>/dev/null; then
        pass "Module available: $dep"
    else
        fail "Missing dependency: $dep (run: uv pip install -r tools/swarm-kvm/mcp-bridge/requirements.txt)"
    fi
done

# 3. Test suite
echo ""
echo "3. Test Suite"
if python3 -m pytest tools/swarm-kvm/tests/ -q --tb=no &> /dev/null; then
    TEST_COUNT=$(python3 -m pytest tools/swarm-kvm/tests/ --collect-only -q 2>/dev/null | grep -c "<Function" || echo "0")
    pass "All tests passing ($TEST_COUNT tests)"
else
    fail "Tests failing — run: pytest tools/swarm-kvm/tests/ -v"
fi

# 4. Capture node
echo ""
echo "4. Capture Node"
if [ -f "tools/swarm-kvm/capture-node/capture_server.py" ]; then
    pass "capture_server.py exists"
else
    fail "capture_server.py missing"
fi

if [ -f "tools/swarm-kvm/capture-node/Dockerfile" ]; then
    pass "Dockerfile exists"
else
    fail "Dockerfile missing"
fi

if [ -f "tools/swarm-kvm/capture-node/capture_node.nomad" ]; then
    pass "Nomad job spec exists"
else
    fail "Nomad job spec missing"
fi

# 5. ESP32 actuator
echo ""
echo "5. ESP32 Actuator"
if [ -f "tools/swarm-kvm/esp32-actuator/platformio.ini" ]; then
    pass "platformio.ini exists"
else
    fail "platformio.ini missing"
fi

if [ -f "tools/swarm-kvm/esp32-actuator/src/main.c" ]; then
    pass "main.c exists"
else
    fail "main.c missing"
fi

if [ -f "tools/swarm-kvm/esp32-actuator/include/config.h.example" ]; then
    pass "config.h.example exists"
else
    fail "config.h.example missing"
fi

if [ -f "tools/swarm-kvm/esp32-actuator/include/config.h" ]; then
    warn "config.h exists — ensure it's in .gitignore"
    if git check-ignore tools/swarm-kvm/esp32-actuator/include/config.h &> /dev/null; then
        pass "config.h is gitignored"
    else
        fail "config.h is NOT gitignored — add to .gitignore"
    fi
else
    info "config.h not created yet (expected — copy from config.h.example)"
fi

# 6. MCP bridge
echo ""
echo "6. MCP Bridge"
if [ -f "tools/swarm-kvm/mcp-bridge/server.py" ]; then
    pass "server.py exists"
else
    fail "server.py missing"
fi

if [ -f "tools/swarm-kvm/mcp-bridge/bridge_core.py" ]; then
    pass "bridge_core.py exists"
else
    fail "bridge_core.py missing"
fi

if [ -f "tools/swarm-kvm/mcp-bridge/bindings.example.json" ]; then
    pass "bindings.example.json exists"
else
    fail "bindings.example.json missing"
fi

if [ -f "tools/swarm-kvm/mcp-bridge/bindings.json" ]; then
    warn "bindings.json exists — ensure it's in .gitignore"
    if git check-ignore tools/swarm-kvm/mcp-bridge/bindings.json &> /dev/null; then
        pass "bindings.json is gitignored"
    else
        fail "bindings.json is NOT gitignored — add to .gitignore"
    fi
else
    info "bindings.json not created yet (expected — copy from bindings.example.json)"
fi

# 6b. Bringup controller
echo ""
echo "6b. Bringup Controller"
for f in "tools/swarm-kvm/bringup-controller/controller.py" \
         "tools/swarm-kvm/bringup-controller/vlm_client.py" \
         "tools/swarm-kvm/bringup-controller/targets.yaml" \
         "tools/swarm-kvm/bringup-controller/Dockerfile" \
         "tools/swarm-kvm/bringup-controller/bringup_controller.nomad" \
         "tools/swarm-kvm/bringup-controller/profiles/dell_optiplex_7090.yaml"; do
    if [ -f "$f" ]; then
        pass "$f exists"
    else
        fail "$f missing"
    fi
done

if python3 -c "import yaml" 2>/dev/null; then
    pass "Module available: yaml (PyYAML)"
else
    fail "Missing dependency: PyYAML (run: uv pip install pyyaml)"
fi

# 7. Hardware smoke test
echo ""
echo "7. Hardware Smoke Test"
if [ -f "tools/swarm-kvm/hardware_smoke_test.sh" ]; then
    pass "hardware_smoke_test.sh exists"
    if [ -x "tools/swarm-kvm/hardware_smoke_test.sh" ]; then
        pass "hardware_smoke_test.sh is executable"
    else
        warn "hardware_smoke_test.sh is not executable (run: chmod +x tools/swarm-kvm/hardware_smoke_test.sh)"
    fi
else
    fail "hardware_smoke_test.sh missing"
fi

# 8. Documentation
echo ""
echo "8. Documentation"
DOCS=("README.md" "IMPLEMENTATION_SUMMARY.md" "AUDIT_REPORT.md")
for doc in "${DOCS[@]}"; do
    if [ -f "tools/swarm-kvm/$doc" ]; then
        pass "$doc exists"
    else
        fail "$doc missing"
    fi
done

# 9. Git status
echo ""
echo "9. Git Status"
if git diff-index --quiet HEAD -- tools/swarm-kvm/ 2>/dev/null; then
    pass "No uncommitted changes in tools/swarm-kvm/"
else
    CHANGED=$(git status --short tools/swarm-kvm/ | wc -l)
    warn "$CHANGED uncommitted file(s) in tools/swarm-kvm/"
fi

# 10. Security check
echo ""
echo "10. Security Check"
if grep -r "WIFI_PASSWORD.*=.*\"" tools/swarm-kvm/esp32-actuator/include/ 2>/dev/null | grep -v "example" | grep -v ".gitignore"; then
    fail "Potential hardcoded WiFi password found — check config.h"
else
    pass "No hardcoded credentials found"
fi

if grep -r "mqtt.*password" tools/swarm-kvm/mcp-bridge/*.py 2>/dev/null; then
    warn "Potential MQTT password in code — verify it's not hardcoded"
else
    pass "No hardcoded MQTT credentials"
fi

# Summary
echo ""
echo "========================================"
echo "Pre-Flight Summary"
echo "========================================"
pass "All critical checks passed"
echo ""
info "Next steps:"
info "  1. Copy config.h.example → config.h and fill in credentials"
info "  2. Copy bindings.example.json → bindings.json and configure targets"
info "  3. Flash ESP32: cd tools/swarm-kvm/esp32-actuator && pio run && pio run --target upload"
info "  4. Build capture node: cd tools/swarm-kvm/capture-node && docker build -t capture-node:local ."
info "  5. Run hardware smoke test: ./tools/swarm-kvm/hardware_smoke_test.sh"
info "  6. Deploy via Nomad or run standalone"
echo ""

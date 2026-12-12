#!/usr/bin/env bash
#
# Swarm KVM Hardware Smoke Test
# 
# Validates all components against real hardware before production deployment.
# Run this AFTER flashing ESP32 and plugging in USB capture cards.
#
# Usage:
#   ./hardware_smoke_test.sh <capture_node_url> <esp32_actuator_id> <mqtt_broker>
#
# Example:
#   ./hardware_smoke_test.sh http://192.168.1.100:8095 esp32-kvm-01 192.168.1.216

set -euo pipefail

CAPTURE_URL="${1:-http://localhost:8095}"
ACTUATOR_ID="${2:-esp32-kvm-01}"
MQTT_BROKER="${3:-localhost}"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

pass() { echo -e "${GREEN}✅ PASS${NC}: $1"; }
fail() { echo -e "${RED}❌ FAIL${NC}: $1"; exit 1; }
warn() { echo -e "${YELLOW}⚠️  WARN${NC}: $1"; }
info() { echo -e "${YELLOW}ℹ️  INFO${NC}: $1"; }

echo "========================================"
echo "Swarm KVM Hardware Smoke Test"
echo "========================================"
echo "Capture Node: $CAPTURE_URL"
echo "Actuator ID:  $ACTUATOR_ID"
echo "MQTT Broker:  $MQTT_BROKER"
echo ""

# Test 1: Capture node health
echo "Test 1: Capture node health check"
if curl -sf "$CAPTURE_URL/health" | grep -q '"status":"healthy"'; then
    pass "Capture node is healthy"
else
    fail "Capture node /health endpoint failed"
fi

# Test 2: Frame grab (no settle)
echo "Test 2: Frame grab (single frame)"
FRAME_FILE="/tmp/swarm-kvm-test-frame-$$.jpg"
if curl -sf "$CAPTURE_URL/frame" -o "$FRAME_FILE" && [ -s "$FRAME_FILE" ]; then
    SIZE=$(stat -f%z "$FRAME_FILE" 2>/dev/null || stat -c%s "$FRAME_FILE" 2>/dev/null)
    if [ "$SIZE" -gt 1000 ]; then
        pass "Frame grabbed successfully (${SIZE} bytes)"
        rm -f "$FRAME_FILE"
    else
        fail "Frame too small (${SIZE} bytes) — likely black frame or V4L2 error"
    fi
else
    fail "Frame grab failed"
fi

# Test 3: Frame grab with settle
echo "Test 3: Frame grab with settle logic"
SETTLED=$(curl -sf "$CAPTURE_URL/frame?settle=true&timeout=3" -D - -o /dev/null | grep -i "x-settled" | tr -d '\r' | cut -d: -f2 | xargs)
if [ "$SETTLED" = "true" ]; then
    pass "Frame settled within timeout"
else
    warn "Frame did not settle (may be normal if screen is actively changing)"
fi

# Test 4: OCR endpoint (optional)
echo "Test 4: OCR endpoint (optional)"
OCR_RESPONSE=$(curl -sf "$CAPTURE_URL/ocr" 2>/dev/null || echo '{"detail":"OCR unavailable"}')
if echo "$OCR_RESPONSE" | grep -q '"text"'; then
    pass "OCR endpoint working"
else
    warn "OCR unavailable (expected if Tesseract not installed)"
fi

# Test 5: MQTT broker connectivity
echo "Test 5: MQTT broker connectivity"
if command -v mosquitto_pub &> /dev/null; then
    if timeout 2 mosquitto_pub -h "$MQTT_BROKER" -t "kvm/$ACTUATOR_ID/test" -m "smoke-test" 2>/dev/null; then
        pass "MQTT broker reachable"
    else
        fail "Cannot connect to MQTT broker at $MQTT_BROKER"
    fi
else
    warn "mosquitto_pub not installed; skipping MQTT test"
    warn "Install with: sudo apt-get install mosquitto-clients"
fi

# Test 6: ESP32 HID keyboard detection (requires target machine with spare USB port)
echo "Test 6: ESP32 HID keyboard detection"
info "This test requires a target machine with the ESP32 plugged into a USB port."
info "Check if the ESP32 appears as a USB HID keyboard:"
info "  Linux:   lsusb | grep -i 'keyboard\\|hid'"
info "  macOS:   system_profiler SPUSBDataType | grep -A5 -i keyboard"
info "  Windows: Device Manager → Keyboards"
echo ""
read -p "Did you detect the ESP32 as a keyboard? (y/n) " -n 1 -r
echo
if [[ $REPLY =~ ^[Yy]$ ]]; then
    pass "ESP32 detected as HID keyboard"
else
    fail "ESP32 not detected as keyboard — check USB cable, VBUS isolation, TinyUSB descriptors"
fi

# Test 7: Keystroke injection (requires manual verification)
echo "Test 7: Keystroke injection test"
info "Sending DEL key spam to target machine..."
info "If target is at BIOS/boot menu, it should enter BIOS setup."
echo ""
read -p "Is the ESP32 plugged into a target machine? (y/n) " -n 1 -r
echo
if [[ $REPLY =~ ^[Yy]$ ]]; then
    # Use MCP bridge or direct MQTT to send macro
    info "Sending: spam_key(DEL, 150ms, 3000ms)"
    if command -v mosquitto_pub &> /dev/null; then
        mosquitto_pub -h "$MQTT_BROKER" \
            -t "kvm/$ACTUATOR_ID/hid/macro" \
            -m '{"key":"DEL","interval_ms":150,"duration_ms":3000}'
        info "Command sent. Check target machine screen for BIOS entry."
        read -p "Did the target enter BIOS or respond to keystrokes? (y/n) " -n 1 -r
        echo
        if [[ $REPLY =~ ^[Yy]$ ]]; then
            pass "Keystroke injection working"
        else
            fail "No response from target — check MQTT subscription, WiFi connection, HID protocol"
        fi
    else
        warn "mosquitto_pub not installed; skipping keystroke test"
    fi
else
    info "Skipping keystroke test (no target connected)"
fi

# Test 8: VBUS power isolation warning
echo "Test 8: VBUS power isolation check"
info "On dual-USB-C ESP32-S3 devkits, check for VBUS back-powering:"
info "  1. Power ESP32 from UART/programming port"
info "  2. Plug OTG port into target server"
info "  3. Measure voltage between ESP32 5V pin and target USB shell"
info "  4. If >0.5V, you have back-powering — cut VBUS wire on one cable"
echo ""
read -p "Have you verified VBUS isolation? (y/n/skip) " -n 1 -r
echo
if [[ $REPLY =~ ^[Ss] ]]; then
    info "Skipping VBUS check"
elif [[ $REPLY =~ ^[Yy] ]]; then
    pass "VBUS isolation verified"
else
    warn "VBUS isolation not verified — risk of back-powering target motherboard"
fi

echo ""
echo "========================================"
echo "Smoke Test Summary"
echo "========================================"
pass "All critical tests passed"
echo ""
info "Next steps:"
info "  1. Deploy capture nodes via Nomad (capture_node.nomad)"
info "  2. Configure MCP bridge bindings.json"
info "  3. Test agent workflow with acquire_session → verify_binding → grab_screen"
echo ""

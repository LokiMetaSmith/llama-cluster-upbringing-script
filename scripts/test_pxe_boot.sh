#!/usr/bin/env bash
# ==============================================================================
# test_pxe_boot.sh - Test PXE Boot Infrastructure Readiness
# ==============================================================================
# Validates that all PXE components are working before client deployment
#
# Usage:
#   ./scripts/test_pxe_boot.sh [control_node_ip]
# ==============================================================================

set -uo pipefail

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

# Default to control node IP
CONTROL_NODE="${1:-192.168.1.216}"
PXE_HTTP_PORT=8093

echo -e "\n${BOLD}${CYAN}============================================================${NC}"
echo -e "${BOLD}${CYAN} 🧪 PXE Boot Infrastructure Test${NC}"
echo -e "${BOLD}${CYAN} Testing Control Node: ${CONTROL_NODE}${NC}"
echo -e "${BOLD}${CYAN}============================================================${NC}"

TESTS_PASSED=0
TESTS_FAILED=0

# Test function
test_component() {
    local test_name="$1"
    local test_command="$2"
    
    echo -ne "  • ${test_name}... "
    if eval "$test_command" >/dev/null 2>&1; then
        echo -e "${GREEN}PASS${NC}"
        ((TESTS_PASSED++))
        return 0
    else
        echo -e "${RED}FAIL${NC}"
        ((TESTS_FAILED++))
        return 1
    fi
}

echo -e "\n${BOLD}[1/4] Network Connectivity Tests:${NC}"

# Test 1: Ping control node
test_component "Ping control node" "ping -c 1 -W 2 ${CONTROL_NODE}"

# Test 2: HTTP server accessible
test_component "HTTP server (port ${PXE_HTTP_PORT})" "curl -s -f --max-time 5 http://${CONTROL_NODE}:${PXE_HTTP_PORT}/ >/dev/null"

# Test 3: TFTP server accessible (using timeout and nc)
test_component "TFTP server (port 69)" "timeout 2 bash -c 'echo | nc -u -w1 ${CONTROL_NODE} 69' >/dev/null 2>&1"

echo -e "\n${BOLD}[2/4] PXE Asset Availability Tests:${NC}"

# Test 4: boot.ipxe accessible
test_component "boot.ipxe script" "curl -s -f --max-time 5 http://${CONTROL_NODE}:${PXE_HTTP_PORT}/boot.ipxe | grep -q '#!ipxe'"

# Test 5: preseed.cfg accessible
test_component "preseed.cfg configuration" "curl -s -f --max-time 5 http://${CONTROL_NODE}:${PXE_HTTP_PORT}/preseed.cfg | grep -q 'debian-installer'"

# Test 6: Debian kernel accessible
test_component "Debian kernel (linux)" "curl -s -f --max-time 10 -I http://${CONTROL_NODE}:${PXE_HTTP_PORT}/debian/linux | grep -q '200 OK'"

# Test 7: Debian initrd accessible
test_component "Debian initrd (initrd.gz)" "curl -s -f --max-time 10 -I http://${CONTROL_NODE}:${PXE_HTTP_PORT}/debian/initrd.gz | grep -q '200 OK'"

echo -e "\n${BOLD}[3/4] Bootloader Tests:${NC}"

# Test 8: undionly.kpxe (BIOS bootloader) via TFTP
if command -v tftp >/dev/null 2>&1; then
    test_component "undionly.kpxe (BIOS)" "echo 'get undionly.kpxe' | tftp -i ${CONTROL_NODE} >/dev/null 2>&1 && [ -f undionly.kpxe ] && rm -f undionly.kpxe"
    
    # Test 9: ipxe.efi (UEFI bootloader) via TFTP
    test_component "ipxe.efi (UEFI)" "echo 'get ipxe.efi' | tftp -i ${CONTROL_NODE} >/dev/null 2>&1 && [ -f ipxe.efi ] && rm -f ipxe.efi"
else
    echo -e "  • ${YELLOW}TFTP client not available, skipping bootloader tests${NC}"
fi

echo -e "\n${BOLD}[4/4] Content Validation Tests:${NC}"

# Test 10: boot.ipxe contains required menu items
test_component "boot.ipxe has Debian menu" "curl -s http://${CONTROL_NODE}:${PXE_HTTP_PORT}/boot.ipxe | grep -q 'debian-auto'"

# Test 11: boot.ipxe points to correct server
test_component "boot.ipxe uses correct server IP" "curl -s http://${CONTROL_NODE}:${PXE_HTTP_PORT}/boot.ipxe | grep -q 'set server_ip ${CONTROL_NODE}'"

# Test 12: preseed has automated installation config
test_component "preseed.cfg has automated config" "curl -s http://${CONTROL_NODE}:${PXE_HTTP_PORT}/preseed.cfg | grep -qE '(debian-installer|partman-auto|d-i)'"

# Summary
echo -e "\n${BOLD}${CYAN}============================================================${NC}"
echo -e "${BOLD} Test Summary:${NC}"
echo -e "  ${GREEN}Passed:${NC} ${TESTS_PASSED}"
echo -e "  ${RED}Failed:${NC} ${TESTS_FAILED}"
echo -e "${BOLD}${CYAN}============================================================${NC}"

if [ $TESTS_FAILED -eq 0 ]; then
    echo -e "\n${BOLD}${GREEN}✅ All PXE infrastructure tests passed!${NC}"
    echo -e "${BOLD}${GREEN}✅ Ready for client deployment${NC}\n"
    exit 0
else
    echo -e "\n${BOLD}${RED}❌ Some tests failed. Please review the issues above.${NC}"
    echo -e "${BOLD}${YELLOW}Check the control node logs and service status before deploying clients.${NC}\n"
    exit 1
fi

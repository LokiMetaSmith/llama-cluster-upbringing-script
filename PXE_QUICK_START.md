# PXE Boot Quick Start Guide
**For deploying 3-10 computers to the cluster**

## ✅ Infrastructure Status: READY

All PXE components are operational and tested:
- ✅ DHCP Server (UDP 67) - Range: 192.168.1.200-192.168.1.240
- ✅ TFTP Server (UDP 69) - Serving bootloaders
- ✅ HTTP Server (TCP 8093) - Serving boot scripts and installer
- ✅ Boot assets verified and accessible
- ✅ Preseed automation configured

## 🚀 Deployment Steps

### Option 1: Automated Deployment (Recommended)

Use the test script to verify everything is working before deployment:

```bash
# From your workstation, test the PXE infrastructure:
./scripts/test_pxe_boot.sh 192.168.1.216
```

If all tests pass, proceed to client deployment.

### Option 2: Manual Client Setup

#### Step 1: Prepare Each Client Machine

For each computer (3-10 total):

1. **Enter BIOS/UEFI Setup:**
   - Power on the machine
   - Press DEL, F2, F10, or F12 (varies by manufacturer) to enter BIOS/UEFI

2. **Configure Boot Order:**
   - Navigate to "Boot" or "Boot Priority" menu
   - Enable "Network Boot" or "PXE Boot"
   - Set network card (NIC/PXE) as **first boot device**
   - **Disable Secure Boot** (if present)
   - Save changes and exit

3. **Verify Network Connection:**
   - Ensure Ethernet cable is connected
   - Link light should be on (usually green/amber)

#### Step 2: Boot from Network

1. **Power on the machine**
2. **Watch for PXE boot messages:**
   ```
   PXE-E61: Media test failure, check cable
   PXE-E32: PXE boot ROM disabled
   ```
   If you see these, check BIOS settings and network cable.

3. **Successful boot should show:**
   ```
   iPXE (https://ipxe.org) 00:03.0 1A21 PCI ID 8086:100E
   Probing net0...
   DHCP /tftp 192.168.1.216...
   ```

4. **Boot Menu Appears:**
   ```
   ==============================================================================
    Pipecat Swarm Autonomous Network Boot & Recovery (Station: XX:XX:XX:XX:XX:XX)
   ==============================================================================
   
   Querying cluster controller for boot decision...
   
   menu Pipecat Cluster Network Boot
   item --gap --             ------------------------- Deployment -------------------------
   item local                [Default] Boot from Local Drive
   item debian-auto          Automated Debian 12 Netboot Installer (Hands-Free)
   item live-audit           Autonomous Health Audit & Recovery (RAMOS)
   item shell                iPXE Interactive Shell
   ```

5. **Select "debian-auto"** (or wait 5 seconds for default)
   - Use arrow keys to select "debian-auto"
   - Press ENTER

6. **Installation Begins:**
   ```
   Booting Automated Debian 12 Installer from http://192.168.1.216:8093/debian...
   ```

7. **Wait for Installation (~15-20 minutes):**
   - Kernel and initrd download: ~30 seconds
   - Debian installation: ~15-20 minutes (network dependent)
   - Automatic reboot when complete

#### Step 3: Post-Installation Verification

After the machine reboots:

1. **Wait for boot to complete** (~1-2 minutes)
2. **Verify network connectivity:**
   ```bash
   # Machine should have DHCP address in 192.168.1.200-240 range
   ip addr show
   ```

3. **Test SSH access:**
   ```bash
   # From your workstation:
   ssh pipecatapp@<machine-ip>
   # Password: pipecat
   ```

4. **Verify sudo access:**
   ```bash
   sudo whoami
   # Should output: root
   ```

## 📊 Monitoring Deployment

### Watch PXE Server Logs (Real-time)

```bash
# SSH to control node and watch logs:
ssh pipecatapp@192.168.1.216

# Watch DHCP and TFTP activity:
sudo docker logs -f pxe-server-8d34ebd8-e417-d560-e87f-4ab3456ee175

# Or watch specific services:
sudo docker exec pxe-server-8d34ebd8-e417-d560-e87f-4ab3456ee175 tail -f /var/log/nginx/access.log
```

### Check DHCP Leases

```bash
# See which machines have received DHCP leases:
ssh pipecatapp@192.168.1.216
sudo docker exec pxe-server-8d34ebd8 cat /var/lib/dhcp/dhcpd.leases
```

### Monitor Installation Progress

```bash
# Watch HTTP server logs for kernel/initrd downloads:
ssh pipecatapp@192.168.1.216
sudo docker exec pxe-server-8d34ebd8-e417-d560-e87f-4ab3456ee175 tail -f /var/log/nginx/access.log | grep -E "(linux|initrd|preseed)"
```

## 🔧 Troubleshooting

### Problem: Machine Doesn't PXE Boot

**Checklist:**
1. ✅ BIOS/UEFI: Network boot enabled?
2. ✅ BIOS/UEFI: Network card first in boot order?
3. ✅ BIOS/UEFI: Secure Boot disabled?
4. ✅ Network cable connected and link light on?
5. ✅ Same network/subnet as PXE server (192.168.1.0/24)?

**Debug Steps:**
```bash
# On control node, check if DHCP is receiving requests:
ssh pipecatapp@192.168.1.216
sudo docker exec pxe-server-8d34ebd8 tcpdump -i any port 67 -n

# You should see DHCP DISCOVER packets when client boots
```

### Problem: "PXE-E61: Media test failure"

**Cause:** Network cable disconnected or switch port not active

**Fix:**
1. Check Ethernet cable connection
2. Try different switch port
3. Verify switch port is enabled
4. Check NIC link light on client machine

### Problem: "No configuration file found" or TFTP Timeout

**Cause:** TFTP server not responding or firewall blocking

**Fix:**
```bash
# Verify TFTP server is running:
ssh pipecatapp@192.168.1.216
sudo docker exec pxe-server-8d34ebd8 supervisorctl status tftpd

# Check firewall rules:
sudo ufw status | grep 69

# If needed, allow TFTP:
sudo ufw allow 69/udp
```

### Problem: Boot Menu Appears but Installation Fails

**Cause:** HTTP server not accessible or files missing

**Debug:**
```bash
# Test HTTP server from client network:
curl http://192.168.1.216:8093/boot.ipxe
curl http://192.168.1.216:8093/debian/linux

# Check nginx logs:
ssh pipecatapp@192.168.1.216
sudo docker exec pxe-server-8d34ebd8 tail -f /var/log/nginx/error.log
```

### Problem: Installation Hangs or Fails Mid-Process

**Cause:** Network issue, mirror unreachable, or hardware problem

**Debug:**
1. Check if machine can reach Debian mirrors:
   ```bash
   # After installation completes (if it does):
   ping ftp.us.debian.org
   ```

2. Check DHCP lease duration (may be too short):
   ```bash
   ssh pipecatapp@192.168.1.216
   sudo docker exec pxe-server-8d34ebd8 cat /etc/dhcp/dhcpd.conf | grep lease
   ```

3. Monitor installation via serial console (if available)

## 📝 Post-Deployment: Add Nodes to Cluster

Once all machines are installed and accessible via SSH:

### 1. Update Ansible Inventory

Edit `inventory.yaml` to add new nodes:

```yaml
worker_nodes:
  hosts:
    pipecat:
      ansible_host: 100.64.0.1
      lan_ip: 192.168.1.216
    pipecat-node-1:  # New node
      ansible_host: 100.64.0.X  # Tailscale IP (after Tailscale install)
      lan_ip: 192.168.1.X       # LAN IP from DHCP
    # Add more nodes as needed
```

### 2. Install Tailscale on New Nodes

```bash
# On each new node:
ssh pipecatapp@192.168.1.X
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```

### 3. Run Cluster Provisioning

```bash
# From control node:
cd /home/pipecatapp/llama-cluster-upbringing-script

# Provision all worker nodes:
ansible-playbook -i inventory.yaml playbook.yaml --limit worker_nodes
```

### 4. Verify Cluster Status

```bash
# Check Nomad nodes:
sudo nomad node status

# Check Consul members:
sudo consul members

# Check all services:
sudo nomad status
```

## 🎯 Success Criteria

Your deployment is successful when:

- ✅ All 3-10 machines PXE boot successfully
- ✅ Debian 12 installs automatically on each machine
- ✅ Each machine is accessible via SSH (pipecatapp/pipecat)
- ✅ Each machine has sudo access
- ✅ Each machine has network connectivity
- ✅ Machines can be added to Ansible inventory
- ✅ Cluster provisioning completes successfully

## 📚 Additional Resources

- **Full PXE Documentation:** `docs/manual/PXE_BOOT_SETUP.md`
- **Deployment Status:** `PXE_DEPLOYMENT_STATUS.md`
- **Test Script:** `./scripts/test_pxe_boot.sh`
- **Verification Script:** `./scripts/verify_pxe_server.sh`
- **Troubleshooting Guide:** See "Troubleshooting" section above

## 🆘 Need Help?

If you encounter issues:

1. **Check logs first:**
   ```bash
   ssh pipecatapp@192.168.1.216
   sudo docker logs pxe-server-8d34ebd8-e417-d560-e87f-4ab3456ee175
   ```

2. **Run verification:**
   ```bash
   sudo ./scripts/verify_pxe_server.sh
   ```

3. **Test infrastructure:**
   ```bash
   ./scripts/test_pxe_boot.sh 192.168.1.216
   ```

4. **Review troubleshooting section above**

---

**Ready to deploy!** Start with one machine to test, then deploy the remaining 2-9 machines. Good luck! 🚀

# PXE Deployment Action Plan
**Date:** 2026-12-12  
**Objective:** Deploy 3-10 computers to the cluster via PXE boot

## ✅ Current Status: READY

The PXE infrastructure is **fully operational** and tested. All components are working:
- DHCP, TFTP, and HTTP servers running in Nomad container
- All boot assets present and accessible
- Automated Debian 12 installation configured
- Network capacity sufficient (41 addresses available)

## 🎯 Immediate Next Steps

### Step 1: Review Documentation (5 minutes)
Read these files to understand the deployment process:
1. `PXE_READINESS_SUMMARY.md` - Executive summary and status
2. `PXE_QUICK_START.md` - Step-by-step deployment guide
3. `PXE_DEPLOYMENT_STATUS.md` - Detailed infrastructure status

### Step 2: Test Infrastructure (2 minutes)
Run the test script to verify everything is working:
```bash
./scripts/test_pxe_boot.sh 192.168.1.216
```
Expected: All 10 tests should pass ✅

### Step 3: Deploy First Machine (20-25 minutes)
**Recommended: Test with one machine first**

1. **Prepare the machine:**
   - Enter BIOS/UEFI (DEL/F2/F10/F12 during boot)
   - Enable "Network Boot" or "PXE Boot"
   - Set network card as first boot device
   - Disable Secure Boot
   - Save and exit

2. **Boot from network:**
   - Power on the machine
   - Watch for iPXE boot messages
   - Boot menu should appear automatically

3. **Select installation:**
   - Choose "debian-auto" from menu (or wait 5s for default)
   - Installation begins automatically
   - Wait ~15-20 minutes for completion

4. **Verify installation:**
   - Machine reboots automatically
   - Wait for boot to complete (~1-2 minutes)
   - Test SSH access: `ssh pipecatapp@<machine-ip>`
   - Password: `pipecat`
   - Test sudo: `sudo whoami`

### Step 4: Monitor Progress (Optional)
While the first machine installs, monitor from control node:
```bash
# SSH to control node
ssh pipecatapp@192.168.1.216

# Watch PXE server logs in real-time
sudo docker logs -f pxe-server-8d34ebd8-e417-d560-e87f-4ab3456ee175

# In another terminal, watch DHCP leases
watch -n 2 'sudo docker exec pxe-server-8d34ebd8-e417-d560-e87f-4ab3456ee175 cat /var/lib/dhcp/dhcpd.leases | grep -A5 lease'
```

### Step 5: Deploy Remaining Machines (2-9 machines)
Once first machine succeeds:

**Option A: Sequential Deployment**
- Deploy one machine at a time
- Verify each before proceeding to next
- Total time: ~20-25 minutes per machine

**Option B: Parallel Deployment**
- Power on multiple machines simultaneously
- Monitor DHCP leases to track progress
- Total time: ~20-25 minutes for all machines

**For each machine:**
1. Configure BIOS/UEFI for network boot
2. Boot from network
3. Select "debian-auto"
4. Wait for installation
5. Verify SSH access

### Step 6: Add Machines to Cluster (After All Installed)

Once all 3-10 machines are installed and accessible:

1. **Install Tailscale on each new node:**
```bash
# On each new machine:
ssh pipecatapp@192.168.1.X
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```

2. **Update Ansible inventory:**
Edit `inventory.yaml` to add new nodes:
```yaml
worker_nodes:
  hosts:
    pipecat:
      ansible_host: 100.64.0.1
      lan_ip: 192.168.1.216
    pipecat-node-1:  # Add new nodes
      ansible_host: 100.64.0.X  # Tailscale IP
      lan_ip: 192.168.1.X       # LAN IP
    # ... add more nodes
```

3. **Run cluster provisioning:**
```bash
# From control node:
cd /home/pipecatapp/llama-cluster-upbringing-script
ansible-playbook -i inventory.yaml playbook.yaml --limit worker_nodes
```

4. **Verify cluster status:**
```bash
# Check Nomad nodes
sudo nomad node status

# Check Consul members
sudo consul members

# Check all services
sudo nomad status
```

## 📊 Success Criteria

Your deployment is successful when:

- ✅ All 3-10 machines PXE boot successfully
- ✅ Debian 12 installs automatically on each machine
- ✅ Each machine accessible via SSH (pipecatapp/pipecat)
- ✅ Each machine has sudo access
- ✅ Machines added to Ansible inventory
- ✅ Cluster provisioning completes successfully
- ✅ All nodes appear in Nomad and Consul

## 🔧 Troubleshooting

### If a machine won't PXE boot:
1. Check BIOS/UEFI settings (network boot enabled, first boot device)
2. Verify network cable connection (link light on)
3. Check DHCP logs on control node
4. See `PXE_QUICK_START.md` troubleshooting section

### If installation fails:
1. Check HTTP server accessibility: `curl http://192.168.1.216:8093/boot.ipxe`
2. Check nginx logs: `sudo docker exec pxe-server-8d34ebd8 tail -f /var/log/nginx/error.log`
3. Verify Debian mirror connectivity
4. See `PXE_QUICK_START.md` troubleshooting section

### If SSH doesn't work after installation:
1. Verify machine has IP: `ip addr show`
2. Check SSH service: `sudo systemctl status ssh`
3. Verify firewall allows SSH: `sudo ufw status`
4. Try ping: `ping 192.168.1.X`

## 📚 Resources

- **Quick Start Guide:** `PXE_QUICK_START.md`
- **Readiness Summary:** `PXE_READINESS_SUMMARY.md`
- **Deployment Status:** `PXE_DEPLOYMENT_STATUS.md`
- **Test Script:** `./scripts/test_pxe_boot.sh`
- **Verification Script:** `./scripts/verify_pxe_server.sh`
- **Full PXE Docs:** `docs/manual/PXE_BOOT_SETUP.md`

## ⏱️ Time Estimates

- **Documentation review:** 5 minutes
- **Infrastructure test:** 2 minutes
- **First machine deployment:** 20-25 minutes
- **Remaining machines (parallel):** 20-25 minutes
- **Cluster integration:** 15-20 minutes
- **Total time:** ~1 hour (can be extended based on machine count)

## 🚀 Ready to Deploy?

**Yes!** The infrastructure is tested and ready. Start with Step 1 above.

**Recommended approach:**
1. Test with one machine first
2. Verify success
3. Deploy remaining machines
4. Integrate into cluster

**Good luck! 🎉**

---
*Generated by Pi Coding Agent - 2026-12-12*

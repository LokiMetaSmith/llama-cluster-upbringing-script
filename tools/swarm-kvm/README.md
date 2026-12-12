# Swarm KVM: Decoupled Bare-Metal Bring-Up Subsystem

Agent-accessible KVM-over-IP for headless server provisioning without per-node IPMI hardware.

## Architecture

Three independent components expose clean APIs to an AI agent swarm:

1. **capture-node** (USB HDMI capture + Python HTTP service)
   - Grabs on-demand V4L2 frames from any Linux node with a USB capture card
   - Optional `wait_for_settle` logic: polls until two consecutive frames match (screen stable)
   - Exposes `GET /frame`, `GET /ocr`, `GET /health`
   - Dockerized + Nomad job spec for cluster deployment

2. **esp32-actuator** (ESP32-S3 USB HID keyboard emulator)
   - TinyUSB boot-protocol keyboard (6KRO, BIOS-safe)
   - Wi-Fi + MQTT client receives keystroke/type/macro commands
   - Atomic `spam_key(key, interval_ms, duration_ms)` for BIOS entry windows
   - Credentials via `sdkconfig.defaults` + `config.h` template (never committed)

3. **mcp-bridge** (FastMCP server exposing clean tools)
   - `acquire_session(target_id, owner)` — exclusive lease with TTL
   - `verify_binding(target_id)` — NumLock toggle + screen-change check
   - `grab_screen(target_id, wait_for_settle=True)` — frame grab from capture node
   - `send_key(target_id, key, modifiers=[])` — single keystroke
   - `type_text(target_id, text)` — typed string
   - `enter_bios_macro(target_id, key="DEL", interval_ms=150, duration_ms=10000)` — key spam
   - `check_network_bringup(target_id, mac_or_ip)` — DHCP lease + SSH readiness

## Quick Start (Mock Mode)

All components support `--mock` for hardware-free testing:

```bash
# Terminal 1: Start mock capture node
cd tools/swarm-kvm/capture-node
python capture_server.py --mock --port 8095

# Terminal 2: Start mock MCP bridge
cd tools/swarm-kvm/mcp-bridge
python server.py --mock

# Terminal 3: Run tests
cd tools/swarm-kvm
pytest tests/ -v
```

## Production Deployment

### 1. Capture Node (Docker)

Build and deploy:

```bash
cd tools/swarm-kvm/capture-node
docker build -t capture-node:local .
# Deploy via Nomad or run directly:
python capture_server.py --device /dev/video0 --port 8095
```

**Hardware:** USB HDMI capture card (e.g. Elgato HDMI to USB, ~$30) on any Linux node with V4L2 support.

### 2. ESP32-S3 Actuator

**Hardware:** ESP32-S3-DevKitC-1 (dual USB-C) or similar.

**Wiring:**
- USB-C port 1: Power + programming (connect to host PC for flashing)
- USB-C port 2: Data to target server's USB-A port (HID keyboard emulation)
- **WARNING:** Dual-USB-C boards may have VBUS power isolation issues. Use a USB data blocker or cut the VBUS wire on one cable to prevent back-powering.

**Build & Flash:**

```bash
cd tools/swarm-kvm/esp32-actuator

# Install PlatformIO (if not already installed)
pip install platformio

# Fetch the esp_tinyusb managed component (ESP-IDF >= 6 no longer ships it;
# cJSON is vendored in src/ so no other deps are needed)
mkdir -p components && cd components
curl -sSfL -o esp_tinyusb.zip \
  "https://components-file.espressif.com/components/espressif/esp_tinyusb/3.0.1/espressif__esp_tinyusb-v3.0.1.zip"
unzip -q esp_tinyusb.zip && mkdir -p esp_tinyusb
mv CHANGELOG.md CMakeLists.txt CMakeLists_v2.txt Kconfig LICENSE README.md \
   cdc.c descriptors_control.c hints.yml idf_component.yml include include_private \
   mtp sbom.yml storage_blockdev.c storage_sdmmc.c storage_spiflash.c tinyusb \
   tinyusb.c tinyusb_cdc_acm.c tinyusb_console.c tinyusb_msc.c tinyusb_mtp.c \
   tinyusb_net.c tinyusb_pm.c tinyusb_task.c tinyusb_usb_wakeup.c \
   tinyusb_vbus_monitor.c usb_descriptors.c vfs_tinyusb.c test_apps esp_tinyusb/
rm esp_tinyusb.zip && cd ..

# Copy and edit config
cp include/config.h.example include/config.h
# Edit config.h: set WIFI_SSID, WIFI_PASS, MQTT_HOST, MQTT_PORT, ACTUATOR_ID

# Build (verified: ESP-IDF 6.1.0, PlatformIO 6.2.0 -> SUCCESS)
pio run

# Flash (connect USB-C port 1 to host)
pio run --target upload

# Monitor serial output
pio device monitor
```

> **Note:** the MQTT client integration in `src/main.c` is still a placeholder
> (command queue + handler are wired; the broker connection must be added via
> `esp-mqtt` before production use). The HID/TinyUSB stack is complete and
> boots as a BIOS-safe 6KRO boot-protocol keyboard.

**sdkconfig.defaults** (ESP-IDF settings):
- Disable WiFi modem sleep for instant wake
- Enable TinyUSB with HID keyboard class
- Set CPU frequency to 240MHz for responsive MQTT handling

### 3. MCP Bridge (Cluster Service)

Deploy as a Nomad job or run standalone:

```bash
cd tools/swarm-kvm/mcp-bridge

# Install dependencies
pip install -r requirements.txt

# Create bindings file (target_id -> capture_url + actuator_id)
cp bindings.example.json bindings.json
# Edit bindings.json with your actual capture nodes and actuators

# Run in stdio mode (for MCP client integration)
python server.py --bindings bindings.json --mqtt-host mqtt.example.com --mqtt-port 1883
```

**MCP Client Configuration** (e.g., in Claude Desktop or custom agent):

```json
{
  "mcpServers": {
    "swarm-kvm": {
      "command": "python",
      "args": [
        "/path/to/tools/swarm-kvm/mcp-bridge/server.py",
        "--bindings", "/path/to/bindings.json",
        "--mqtt-host", "192.168.1.216",
        "--mqtt-port", "1883"
      ]
    }
  }
}
```

## Binding Configuration

`bindings.json` maps logical target names to physical hardware:

```json
{
  "targets": {
    "node-1": {
      "capture_url": "http://192.168.1.100:8095",
      "actuator_id": "esp32-kvm-01"
    },
    "node-2": {
      "capture_url": "http://192.168.1.101:8095",
      "actuator_id": "esp32-kvm-02"
    }
  }
}
```

## Agent Workflow Example

```python
# Agent pseudocode for PXE boot repair
session = acquire_session("node-3", owner="agent-repair")

# Verify wiring
binding = verify_binding("node-3", owner="agent-repair")
if not binding["ok"]:
    # Screen didn't change after NumLock toggle; binding may be wrong
    log("WARNING: Binding verification failed")

# Grab initial screen state
frame = grab_screen("node-3", owner="agent-repair", wait_for_settle=True)
# Send frame to VLM for analysis
vlm_result = analyze_bios_screen(frame)

# If stuck at boot menu, spam DEL to enter BIOS
enter_bios_macro("node-3", key="DEL", interval_ms=150, duration_ms=5000)

# Wait for BIOS to load, then grab again
time.sleep(2)
bios_frame = grab_screen("node-3", owner="agent-repair", wait_for_settle=True)

# Continue with agent logic...

release_session("node-3", owner="agent-repair")
```

## Testing

All components include comprehensive mock modes and pytest coverage:

```bash
# Run full test suite (37 tests)
cd tools/swarm-kvm
pytest tests/ -v

# Run specific test file
pytest tests/test_session_binding.py -v

# Run with coverage
pytest tests/ --cov=capture-node --cov=mcp-bridge --cov-report=html
```

**Test Coverage:**
- Frame-settle logic (polling, timeout, diff computation)
- Session locking (exclusive leases, TTL expiry, owner validation)
- MQTT payload formatting (key validation, modifier validation, macro bounds)
- Binding verification (NumLock toggle + screen change detection)
- Network bringup (DHCP lease parsing, SSH readiness)
- End-to-end mock bringup flow

## Troubleshooting

### Capture node returns black frames
- Check V4L2 device: `v4l2-ctl --list-devices`
- Ensure capture card is HDMI-enabled (some are composite-only)
- Test with `ffplay /dev/video0` or `mpv /dev/video0`

### ESP32 not recognized as keyboard
- Check TinyUSB descriptors: `bInterfaceSubClass=0x01` (boot), `bInterfaceProtocol=0x01` (keyboard)
- Ensure USB cable supports data (not charge-only)
- Check target server BIOS has USB keyboard support enabled

### MQTT commands not reaching ESP32
- Check WiFi connection in serial monitor
- Verify MQTT broker is reachable: `mosquitto_pub -h <broker> -t kvm/test -m "ping"`
- Check topic format: `kvm/<actuator_id>/hid/key`, `kvm/<actuator_id>/hid/macro`

### Session lease conflicts
- Check `expires_at` timestamps in session logs
- Increase `lease_ttl_s` in `SessionManager` if agent needs longer
- Ensure agents call `release_session()` when done

## Future Extensions

- **Serial bridge:** UART passthrough for console access (stub in `esp32-actuator/src/serial_bridge.c`)
- **Power control:** GPIO-based ATX power button/reset (stub in `esp32-actuator/src/power_control.c`)
- **OCR integration:** Tesseract-based text extraction from BIOS screens
- **Nomad auto-discovery:** Consul service registration for dynamic capture-node discovery

## License

Same as parent repository.

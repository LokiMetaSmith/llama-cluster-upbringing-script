# Strix Halo Split-Execution Agent Setup Guide (iGPU + XDNA2 NPU)

This guide explains how to configure a coding agent (such as **`pi`** or **Antigravity**) to use an AMD Strix Halo (128 GB unified memory) host in **split-execution mode**:

- **Primary Orchestrator (iGPU, `:8080`):** `llama.cpp` (`gfx1151` ROCm) serving `Qwen4-35B-A3B-UD-Q4_K_XL` for multi-step reasoning, coding, and synthesis.
- **Lightweight Sub-Agent (XDNA2 NPU, `:52625`):** `FastFlowLM` (`flm serve`) serving `qwen3.5:2b` for fast, low-power summarization, extraction, classification, and log triage without evicting the iGPU model.

---

## 1. Quick Start (Automated Script)

Run [setup_strix_halo_split.sh](file:///home/loki/Projects/llama-cluster-upbringing-script/scripts/setup_strix_halo_split.sh):

```bash
# On the Strix Halo host (Debian 13 / Kernel 7.0+):
./scripts/setup_strix_halo_split.sh --target host

# On your agent workstation (pointing at the Strix Halo host IP):
./scripts/setup_strix_halo_split.sh --target client --host 192.168.1.229
```

---

## 2. Host Architecture & Requirements (`loki-llm`)

1. **Kernel & IOMMU (`/etc/default/grub`):**
   - Requires `amd_iommu=pt` (IOMMU passthrough — `amd_iommu=off` blocks `amdxdna` from binding `/dev/accel/accel0`), plus `amdgpu.gttsize=131072 ttm.pages_limit=33554432 amdgpu.cwsr_enable=0`.
2. **Memlock Limit (`/etc/security/limits.d/99-npu-memlock.conf`):**
   - `* soft memlock unlimited` and `* hard memlock unlimited` (`ulimit -l` = `unlimited`).
3. **NPU Driver, XRT & Firmware:**
   - `libxrt2`, `libxrt-npu2`, `libxrt-utils`, `libxrt-utils-npu` (`1:2.25.0+` from `trixie-backports`).
   - `/lib/firmware/amdnpu/17f0_11/npu.sbin` updated to **`1.1.2.65`** or newer.
   - `ROCm/FastFlowLM` (`flm` `1.0.15+`) validated with `xrt-smi examine` and `flm validate`.
4. **Separate Ports & Systemd Services:**
   - `llama-server.service` → `0.0.0.0:8080` (`-ngl 99 -c 131072 -np 1 -fa on -t 16 --load-mode none --lazy-mode on -ctk q8_0 -ctv q8_0 --sleep-idle-seconds 1800`)
   - `flm-server.service` → `0.0.0.0:52625` (`LimitMEMLOCK=infinity`, `flm serve qwen3.5:2b --host 0.0.0.0 --port 52625 --pmode turbo --ctx-len 16384`)

---

## 3. Configuring `pi` to Use Qwen 4 + Strix Halo MCP

### A. Register the MCP Server
`strix_mcp_server.py` exposes three tools:
- `strix_halo_health()` — checks both `:8080` (iGPU) and `:52625` (NPU).
- `delegate_to_npu_agent(task_type, system_instruction, prompt, max_tokens=1024)` — sends bounded tasks (`summarize`, `extract`, `classify`, `triage`) to `:52625` with explicit `max_tokens` and automatic fallback to `:8080`.
- `ask_strix_halo(prompt, system_prompt, max_tokens=1024, model="Qwen4-35B-A3B-UD-Q4_K_XL")` — sends heavy reasoning/coding prompts to `:8080`.

Register it in `pi`:
```bash
pi mcp add strix-halo \
  --exposure direct \
  --description "Strix Halo iGPU (Qwen4-35B-A3B) + XDNA2 NPU (FastFlowLM) delegation" \
  -- ~/.local/share/strix-mcp-venv/bin/python3 ~/.local/bin/strix_mcp_server.py
```

Verify registration:
```bash
pi mcp list
```

### B. Add Qwen 4 (`:8080`) & NPU (`:52625`) to `~/.pi/agent/models.json`
The setup script writes `strix-halo` (`Qwen4-35B-A3B-UD-Q4_K_XL` at `http://<HOST>:8080/v1`) and `strix-halo-npu` (`qwen3.5:2b` at `http://<HOST>:52625/v1`) into `~/.pi/agent/models.json` with `api: "openai-completions"` and `thinkingFormat: "qwen-chat-template"`.

Launch `pi` with Qwen 4 directly:
```bash
pi --provider strix-halo --model Qwen4-35B-A3B-UD-Q4_K_XL
```

---

## 4. Operational Guardrails for Agents

- **Always pass explicit `max_tokens`** to `flm serve` (`:52625`) to avoid silent truncation.
- **Keep bounded sub-prompts on the NPU:** Send crisp, self-contained text/log snippets to `delegate_to_npu_agent` rather than full multi-turn transcripts.
- **Avoid concurrent NPU `/dev/accel/accel0` contention:** Keep only `flm-server.service` bound to the NPU; stop `flm-server.service` before swapping NPU models or reloading `amdxdna`.
- **Static DHCP lease:** Pin the Strix Halo host's MAC (`84:47:09:6b:bc:f2` on `loki-llm`) in your router so client URLs don't break on reboot.

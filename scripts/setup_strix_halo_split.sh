#!/usr/bin/env bash
# ==============================================================================
# Shareable Strix Halo (128GB iGPU + XDNA2 NPU) Split-Execution Setup Script
# ==============================================================================
# Sets up:
#   - Host (--target host): ROCm llama.cpp (:8080, Qwen4-35B-A3B) + XRT/FastFlowLM
#     (:52625, qwen3.5:2b on XDNA2 NPU) with systemd user services & linger.
#   - Client (--target client): ~/.local/bin/strix_mcp_server.py + `pi` CLI
#     model & MCP registration pointing at the Strix Halo host.
#
# Usage:
#   ./scripts/setup_strix_halo_split.sh --target host
#   ./scripts/setup_strix_halo_split.sh --target client --host 192.168.1.229
# ==============================================================================

set -euo pipefail

TARGET=""
HOST_IP="127.0.0.1"
GPU_PORT="8080"
NPU_PORT="52625"
PROXY_PORT="8090"
GPU_MODEL="Qwen4-35B-A3B-UD-Q4_K_XL"
NPU_MODEL="qwen3.5:2b"
MODELS_DIR="${HOME}/Models"
LLAMA_ROCM_TAG="b1417"
FLM_VERSION="1.0.15"
NPU_FW_VER="1.1.2.65"

usage() {
  cat <<EOF
Usage: $0 --target <host|client|all> [options]

Options:
  --target <host|client|all>  Component to configure (required)
  --host <ip-or-hostname>     Strix Halo host IP for client config (default: 127.0.0.1)
  --gpu-port <port>           llama-server port (default: 8080)
  --npu-port <port>           flm serve port (default: 52625)
  --proxy-port <port>         Async compaction proxy port (default: 8090)
  --npu-model <tag>           FastFlowLM NPU model tag (default: qwen3.5:2b)
  -h, --help                  Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --target) TARGET="${2:-}"; shift 2 ;;
    --host) HOST_IP="${2:-}"; shift 2 ;;
    --gpu-port) GPU_PORT="${2:-}"; shift 2 ;;
    --npu-port) NPU_PORT="${2:-}"; shift 2 ;;
    --proxy-port) PROXY_PORT="${2:-}"; shift 2 ;;
    --npu-model) NPU_MODEL="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage; exit 1 ;;
  esac
done

if [[ -z "$TARGET" || ! "$TARGET" =~ ^(host|client|all)$ ]]; then
  echo "Error: --target must be one of: host, client, all" >&2
  usage
  exit 1
fi

setup_host() {
  echo "=== [HOST] Checking kernel cmdline & memlock ==="
  if grep -q "amd_iommu=off" /proc/cmdline; then
    echo "WARNING: /proc/cmdline has amd_iommu=off. XDNA2 NPU requires amd_iommu=pt."
    echo "Updating /etc/default/grub (reboot required after setup)..."
    sudo cp /etc/default/grub "/etc/default/grub.bak.$(date +%Y%m%d%H%M%S)"
    sudo sed -i 's/amd_iommu=off/amd_iommu=pt/' /etc/default/grub
    sudo update-grub
  fi

  if [[ ! -f /etc/security/limits.d/99-npu-memlock.conf ]]; then
    printf '* soft memlock unlimited\n* hard memlock unlimited\n' | \
      sudo tee /etc/security/limits.d/99-npu-memlock.conf >/dev/null
  fi

  echo "=== [HOST] Installing XRT (NPU) & FastFlowLM ${FLM_VERSION} ==="
  mkdir -p "${HOME}/npu-setup"
  FLM_DEB="${HOME}/npu-setup/fastflowlm_${FLM_VERSION}_debian13_amd64.deb"
  if [[ ! -f "$FLM_DEB" ]]; then
    curl -fL -o "$FLM_DEB" \
      "https://github.com/ROCm/FastFlowLM/releases/download/v${FLM_VERSION}/fastflowlm_${FLM_VERSION}_debian13_amd64.deb"
  fi
  sudo apt-get update
  sudo apt-get install -y -t trixie-backports libxrt-utils-npu libxrt-utils libxrt-npu2 libxrt2 "$FLM_DEB"

  echo "=== [HOST] Ensuring NPU firmware >= ${NPU_FW_VER} ==="
  FW_DIR="/lib/firmware/amdnpu/17f0_11"
  if [[ -d "$FW_DIR" && ! -f "${FW_DIR}/npu.sbin.${NPU_FW_VER}" ]]; then
    curl -fL -o "${HOME}/npu-setup/npu.sbin.${NPU_FW_VER}" \
      "https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain/amdnpu/17f0_11/npu.sbin.${NPU_FW_VER}"
    sudo cp "${HOME}/npu-setup/npu.sbin.${NPU_FW_VER}" "${FW_DIR}/npu.sbin.${NPU_FW_VER}"
    sudo ln -sfn "npu.sbin.${NPU_FW_VER}" "${FW_DIR}/npu.sbin"
    if lsmod | grep -q "^amdxdna"; then
      sudo modprobe -r amdxdna && sudo modprobe amdxdna || \
        echo "Note: reload amdxdna (or reboot) to apply new NPU firmware."
    fi
  fi

  echo "=== [HOST] Installing llama.cpp ROCm (${LLAMA_ROCM_TAG}, gfx1151) ==="
  if [[ ! -x "${HOME}/.local/llama.cpp/llama-server" ]]; then
    TMP_ZIP="${HOME}/npu-setup/llama-${LLAMA_ROCM_TAG}-ubuntu-rocm-gfx1151-x64.zip"
    curl -fL -o "$TMP_ZIP" \
      "https://github.com/lemonade-sdk/llamacpp-rocm/releases/download/${LLAMA_ROCM_TAG}/llama-${LLAMA_ROCM_TAG}-ubuntu-rocm-gfx1151-x64.zip"
    mkdir -p "${HOME}/.local/llama.cpp"
    unzip -q -o "$TMP_ZIP" -d "${HOME}/.local/llama.cpp"
    rm -f "$TMP_ZIP"
    ln -sfn . "${HOME}/.local/llama.cpp/bin-dist"
  fi

  echo "=== [HOST] Downloading ${GPU_MODEL} & ${NPU_MODEL} ==="
  if [[ ! -d "${MODELS_DIR}/${GPU_MODEL}" ]]; then
    mkdir -p "${MODELS_DIR}/${GPU_MODEL}"
    HF_BIN="$(command -v hf || command -v huggingface-cli || echo "${HOME}/.local/bin/hf")"
    "$HF_BIN" download unsloth/Qwen4-35B-A3B-GGUF \
      --include "UD-Q4_K_XL/*" "mmproj-F16.gguf" \
      --local-dir "${MODELS_DIR}/${GPU_MODEL}"
    if [[ -d "${MODELS_DIR}/${GPU_MODEL}/UD-Q4_K_XL" ]]; then
      mv "${MODELS_DIR}/${GPU_MODEL}/UD-Q4_K_XL/"*.gguf "${MODELS_DIR}/${GPU_MODEL}/"
      rmdir "${MODELS_DIR}/${GPU_MODEL}/UD-Q4_K_XL"
    fi
  fi
  flm pull "${NPU_MODEL}"

  echo "=== [HOST] Configuring systemd user services ==="
  mkdir -p "${HOME}/.config/systemd/user" "${HOME}/.config"
  cat <<EOF > "${HOME}/.config/llama-server.env"
MODE="router"
MODEL=""
MODELS_DIR="${MODELS_DIR}"
MODELS_MAX=1
PORT=${GPU_PORT}
HOST="0.0.0.0"
CTX=131072
PARALLEL=1
THREADS=16
EXTRA_FLAGS="--load-mode none --lazy-mode on -ctk q8_0 -ctv q8_0 --sleep-idle-seconds 1800"
EOF

  cat <<EOF > "${HOME}/.config/systemd/user/flm-server.service"
[Unit]
Description=FastFlowLM NPU Server for AMD Strix Halo
After=network.target

[Service]
Type=simple
LimitMEMLOCK=infinity
ExecStart=/usr/bin/flm serve ${NPU_MODEL} --host 0.0.0.0 --port ${NPU_PORT} --pmode turbo --ctx-len 16384
Restart=on-failure
RestartSec=5s

[Install]
WantedBy=default.target
EOF

  sudo loginctl enable-linger "${USER}" || true

  echo "=== [HOST] Installing hybrid-compaction-proxy (:${PROXY_PORT}) ==="
  PROXY_DIR="${HOME}/.local/share/hybrid-compaction-proxy"
  mkdir -p "${PROXY_DIR}"
  REPO_PROXY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/pipecatapp/services/hybrid_compaction_proxy"
  if [[ -f "${REPO_PROXY_DIR}/main.py" ]]; then
    cp -f "${REPO_PROXY_DIR}/main.py" "${PROXY_DIR}/main.py"
  fi
  if [[ -f "${REPO_PROXY_DIR}/context_store.py" ]]; then
    cp -f "${REPO_PROXY_DIR}/context_store.py" "${PROXY_DIR}/context_store.py"
  fi
  if [[ ! -d "${PROXY_DIR}/.venv" ]]; then
    python3 -m venv "${PROXY_DIR}/.venv"
    "${PROXY_DIR}/.venv/bin/pip" install -q fastapi uvicorn httpx sqlite-vec
  fi
  cat <<EOF > "${HOME}/.config/systemd/user/hybrid-compaction-proxy.service"
[Unit]
Description=Hybrid GPU-NPU Async Rolling Compaction Proxy
After=llama-server.service flm-server.service
Wants=llama-server.service flm-server.service

[Service]
Type=simple
WorkingDirectory=${PROXY_DIR}
Environment=PRIMARY_BASE_URL=http://127.0.0.1:${GPU_PORT}
Environment=COMPACTOR_BASE_URL=http://127.0.0.1:${NPU_PORT}
Environment=COMPACTOR_MODEL=${NPU_MODEL}
Environment=COMPACTOR_DELAY_S=0.25
Environment=SWAP_WATERMARK_CHARS=32000
Environment=CONTEXT_DB_PATH=${PROXY_DIR}/context_memory.db
ExecStart=${PROXY_DIR}/.venv/bin/uvicorn main:app --host 0.0.0.0 --port ${PROXY_PORT}
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF

  systemctl --user daemon-reload
  systemctl --user enable --now llama-server.service flm-server.service hybrid-compaction-proxy.service
  echo "=== [HOST] Done. Verify with: xrt-smi examine && flm validate ==="
}

setup_client() {
  echo "=== [CLIENT] Installing strix_mcp_server.py -> ${HOST_IP} ==="
  VENV_DIR="${HOME}/.local/share/strix-mcp-venv"
  MCP_SCRIPT="${HOME}/.local/bin/strix_mcp_server.py"
  mkdir -p "${HOME}/.local/bin"

  if [[ ! -x "${VENV_DIR}/bin/python3" ]]; then
    python3 -m venv "${VENV_DIR}"
    "${VENV_DIR}/bin/pip" install --quiet --upgrade pip requests mcp
  fi

  cat <<EOF > "${MCP_SCRIPT}"
#!${VENV_DIR}/bin/python3
"""
Strix Halo MCP Server
Exposes iGPU (llama.cpp) and XDNA2 NPU (FastFlowLM) tools on Strix Halo.
"""

import requests
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("strix-halo")

BASE_URL = "http://${HOST_IP}:${GPU_PORT}/v1"
NPU_BASE_URL = "http://${HOST_IP}:${NPU_PORT}/v1"
DEFAULT_GPU_MODEL = "${GPU_MODEL}"
DEFAULT_NPU_MODEL = "${NPU_MODEL}"


def _post_chat(base_url: str, model: str, system_prompt: str, prompt: str, max_tokens: int, timeout: int) -> str:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": max_tokens,
    }
    resp = requests.post(f"{base_url}/chat/completions", json=payload, timeout=timeout)
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"]


@mcp.tool()
def ask_strix_halo(
    prompt: str,
    system_prompt: str = "You are a helpful coding assistant.",
    max_tokens: int = 1024,
    model: str = DEFAULT_GPU_MODEL,
) -> str:
    """Sends a query/prompt to the local AMD Strix Halo iGPU LLM (128GB unified RAM, Qwen4-35B-A3B)."""
    try:
        return _post_chat(BASE_URL, model, system_prompt, prompt, max_tokens, timeout=180)
    except Exception as e:
        return f"Error connecting to Strix Halo at {BASE_URL}: {str(e)}"


@mcp.tool()
def delegate_to_npu_agent(
    task_type: str,
    system_instruction: str,
    prompt: str,
    max_tokens: int = 1024,
) -> str:
    """Delegates a bounded sub-task (summarize, extract, classify, triage) to the XDNA2 NPU sub-agent.
    Falls back to the iGPU Qwen4 orchestrator if the NPU endpoint times out or is unreachable.
    """
    full_system = f"Task type: {task_type}\n{system_instruction}".strip()
    try:
        return _post_chat(NPU_BASE_URL, DEFAULT_NPU_MODEL, full_system, prompt, max_tokens, timeout=60)
    except Exception as npu_err:
        try:
            fallback = _post_chat(BASE_URL, DEFAULT_GPU_MODEL, full_system, prompt, max_tokens, timeout=180)
            return f"[Fallback to iGPU due to NPU error: {npu_err}]\n{fallback}"
        except Exception as gpu_err:
            return f"Error on both NPU ({npu_err}) and iGPU fallback ({gpu_err})"


@mcp.tool()
def strix_halo_health() -> str:
    """Checks the health and active models of both the Strix Halo iGPU (llama.cpp) and NPU (FastFlowLM) servers."""
    parts = []
    for label, url in [("iGPU (llama.cpp :${GPU_PORT})", f"{BASE_URL}/models"), ("NPU (flm :${NPU_PORT})", f"{NPU_BASE_URL}/models")]:
        try:
            resp = requests.get(url, timeout=5)
            resp.raise_for_status()
            parts.append(f"{label}: ONLINE ({resp.text[:300]})")
        except Exception as e:
            parts.append(f"{label}: OFFLINE ({e})")
    return "\n".join(parts)


if __name__ == "__main__":
    mcp.run()
EOF
  chmod +x "${MCP_SCRIPT}"

  if command -v pi >/dev/null 2>&1; then
    echo "=== [CLIENT] Configuring pi CLI (MCP + models.json) ==="
    pi mcp add strix-halo \
      --exposure direct \
      --description "Strix Halo iGPU (Qwen4-35B-A3B) + XDNA2 NPU (FastFlowLM) delegation" \
      -- "${VENV_DIR}/bin/python3" "${MCP_SCRIPT}"

    mkdir -p "${HOME}/.pi/agent"
    python3 - <<PYEOF
import json, pathlib
p = pathlib.Path.home() / ".pi" / "agent" / "models.json"
data = json.loads(p.read_text()) if p.exists() else {}
providers = data.setdefault("providers", {})
providers["strix-halo"] = {
    "baseUrl": "http://${HOST_IP}:${GPU_PORT}/v1",
    "api": "openai-completions",
    "apiKey": "local",
    "models": [
        {
            "id": "${GPU_MODEL}",
            "name": "Qwen4 35B-A3B (Strix Halo iGPU)",
            "reasoning": True,
            "input": ["text", "image"],
            "contextWindow": 131072,
            "maxTokens": 16384,
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
            "compat": {
                "supportsStore": False,
                "supportsReasoningEffort": False,
                "supportsUsageInStreaming": True,
                "supportsStrictMode": False,
                "maxTokensField": "max_tokens",
                "thinkingFormat": "qwen-chat-template"
            }
        }
    ]
}
providers["strix-halo-compact"] = {
    "baseUrl": "http://${HOST_IP}:${PROXY_PORT}/v1",
    "api": "openai-completions",
    "apiKey": "local",
    "models": [
        {
            "id": "${GPU_MODEL}",
            "name": "Qwen4 35B-A3B (Strix Halo Compacting Proxy)",
            "reasoning": True,
            "input": ["text", "image"],
            "contextWindow": 131072,
            "maxTokens": 16384,
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
            "compat": {
                "supportsStore": False,
                "supportsReasoningEffort": False,
                "supportsUsageInStreaming": True,
                "supportsStrictMode": False,
                "maxTokensField": "max_tokens",
                "thinkingFormat": "qwen-chat-template"
            }
        }
    ]
}
providers["strix-halo-npu"] = {
    "baseUrl": "http://${HOST_IP}:${NPU_PORT}/v1",
    "api": "openai-completions",
    "apiKey": "local",
    "models": [
        {
            "id": "${NPU_MODEL}",
            "name": "Qwen3.5 2B (Strix Halo NPU)",
            "reasoning": True,
            "input": ["text"],
            "contextWindow": 16384,
            "maxTokens": 4096,
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}
        }
    ]
}
p.write_text(json.dumps(data, indent=2) + "\n")
print(f"Updated {p}")
PYEOF
  else
    echo "Note: 'pi' CLI not found on PATH; skipped pi MCP/model registration."
  fi

  echo "=== [CLIENT] Verifying endpoints ==="
  curl -sf -o /dev/null "http://${HOST_IP}:${GPU_PORT}/v1/models" && echo "iGPU  :${GPU_PORT} ONLINE" || echo "iGPU  :${GPU_PORT} UNREACHABLE"
  curl -sf -o /dev/null "http://${HOST_IP}:${NPU_PORT}/v1/models" && echo "NPU   :${NPU_PORT} ONLINE" || echo "NPU   :${NPU_PORT} UNREACHABLE"
  curl -sf -o /dev/null "http://${HOST_IP}:${PROXY_PORT}/health" && echo "Proxy :${PROXY_PORT} ONLINE" || echo "Proxy :${PROXY_PORT} UNREACHABLE"
}

case "$TARGET" in
  host) setup_host ;;
  client) setup_client ;;
  all) setup_host; setup_client ;;
esac

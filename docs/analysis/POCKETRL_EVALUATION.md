# PocketRL Evaluation & Skeptic Analysis

**Repository:** [dualverse-ai/pocketrl](https://github.com/dualverse-ai/pocketrl) (`v0.1.0`, Apache-2.0)  
**Target Comparison:** Existing systemic self-improvement stack (`reflection/`, `prompt_engineering/`, `pipecatapp/tools/autoresearch_tool.py`, `memory_service`)  
**Verdict:** **Do NOT add directly** as a core dependency or runtime service. **Incorporate 3 architectural ideas** into our prompt/autoresearch evaluation loops now, and optionally evaluate `pocketrl` later as an isolated offline Nomad batch job only if a ≥ 24 GiB VRAM training GPU is provisioned.

---

## 1. Overview of PocketRL

[PocketRL](https://github.com/dualverse-ai/pocketrl) is a memory-efficient **RLVR (Reinforcement Learning with Verifiable Rewards)** training framework for LLMs (`Qwen2`, `Qwen2.5`, and `Qwen3.5`-style hybrid text models). Its headline claim is training a 7B model with RL on **1× RTX 5090** (peaking at 22.5 GiB VRAM) and a 27B model on **4× RTX 5090s** (31.1 GiB/GPU) without CPU offloading, reducing 7B persistent training memory from ~113 GiB to ~18 GiB.

### Core Technical Mechanisms
1. **ActGRA (`pocketrl/actgra.py`):** Projects each linear layer's gradient onto a rank-128 orthonormal basis $Q$ fitted to its input activations via QR factorization (refreshed every 8 updates), keeping row-wise Adam optimizer state on the small projected gradient instead of the full weight matrix. This cuts 7B optimizer state from 56.74 GiB to 0.61 GiB.
2. **Shared 16-bit Weights + Stochastic Rounding Remainder (`RoundingRemainder` in `pocketrl/actgra.py`):** Eliminates the 32-bit master weights (28.37 GiB at 7B) and separate 16-bit inference weights (14.19 GiB) by sharing BF16 weights between rollout generation and training, using a packed 4-bit (or 8-bit at 1.5B) stochastic rounding remainder (`3.04 GiB` at 7B) so small updates still accumulate.
3. **Dr. GRPO / GRPO Policy Loss (`pocketrl/loss.py`):** Computes group-centered advantages (`group_advantages`) across $G$ sampled completions per prompt and applies a tokenwise clipped surrogate objective (`policy_loss`) with capped importance sampling (`clamp(max=2.0)`) to correct rollout drift.
4. **Minimal Reward Contract (`pocketrl/rewards.py`):** Scores batches via a single Python callable `reward(prompts, completions, **columns) -> list[float]` (`toy`, `boxed-math`, or `module:function`) validated by `score_batch` (strict length and `math.isfinite` checks).

---

## 2. Comparison Against Our Current Self-Improvement Stack

Our repository already implements systemic self-improvement, but at the **agentic, prompt, workflow, and external-memory layers** rather than weight-space RL:

| Dimension | Our Current Stack | PocketRL | Gap / Overlap |
| :--- | :--- | :--- | :--- |
| **Optimization Target** | Prompts, agent Python code, skills, and workflow graphs (`prompt_engineering/evolve.py`, `reflection/reflect.py`, `AutoresearchTool`) | LLM neural network weights (BF16 PyTorch tensors) | **Disjoint layers:** PocketRL tunes base weights; we evolve prompts, tools, and memory. |
| **Execution Loop** | Multi-turn workflows (`TwinService`, `WorkflowRunner`), sandboxed code mutation (`AutoresearchTool`), failure-to-YAML test synthesis (`reflection/adaptation_manager.py`) | Single-turn `prompt -> completion -> scalar reward` batch rollouts | **No agent loop in PocketRL:** No tool calls, multi-turn state, or Nomad/Ansible context. |
| **Selection / Update Rule** | Evolutionary selection (`OpenEvolve` tournament/weighted/novelty in `evolve.py`), binary `exit_code` commit/revert (`AutoresearchTool`) | Group-centered relative advantage (`Dr. GRPO`) + ActGRA gradient update | **Transferable math:** Group-centering (`r - mean(r)`) improves our multi-candidate scoring. |
| **Model & Serving Stack** | Quantized GGUF via `llama-server` (`LFM2.5-1.2B-Instruct-Q4_K_M.gguf`) + external APIs | `torch >= 2.6`, `transformers >= 5.17,<6`, BF16 weights, optional `vllm >= 0.31` | **Format mismatch:** PocketRL cannot train Q4_K_M GGUF weights. |
| **Hardware Target** | Heterogeneous legacy cluster, CPU fallbacks, ROCm considerations (`AGENTS.md`) | RTX 5090 (CUDA 12.8+, 32 GiB VRAM) or H100s | **Hardware mismatch:** 1.5B ActGRA still peaks at 15.8 GiB VRAM. |

---

## 3. Skeptic Routines (Critical Assessment)

Before adopting any part of `pocketrl`, the following skeptical checks apply:

1. **The Category Error ("RLVR = Emergent Self-Improvement"):**
   - `pocketrl` is an **offline RL fine-tuning trainer** for static prompt/answer datasets, not an online autonomous self-improvement system. Adding it to `pipecatapp` will not make our cluster agents self-heal Nomad jobs, fix Ansible playbooks, or refine workflows.
2. **Hardware & Dependency Reality Check:**
   - `pocketrl` requires `torch >= 2.6`, `transformers >= 5.17,<6`, and CUDA 12.8+ (RTX 5090 / H100) for its benchmarked performance. Even its smallest configuration (`paper-1.5b`) peaks at **15.8 GiB VRAM** in BF16.
   - Installing `pocketrl` into the `pipecatapp` runtime violates our **Hierarchy of Stability** (Level 1 < 300 MB RAM startup budget; zero heavy ML imports in core runtime).
3. **The Verifiable Reward Bottleneck (Reward Hacking Risk):**
   - `pocketrl`'s headline gains (`MATH-500`, `AIME`, `AMC`, `Minerva`, `Olympiad`) rely on deterministic math answer grading (`boxed_math`) on models (`Qwen2.5-Math`) that already possess latent math capability.
   - In our domain (conversational assistant, Ansible/Nomad operations, code generation), deterministic verifiers only exist for narrow tasks (e.g., `pytest`, `ansible-lint`, `compileall`). Naive scalar rewards on open-ended agent behavior invite reward hacking (format gaming, trivial outputs).
4. **Package vs. Paper Discrepancy & Maturity (`v0.1.0`):**
   - `README.md` explicitly notes that paper runs used colocated `vllm` with shared weight views, whereas the pip package defaults to a native decoder ("so exact times and peak memory can differ").
   - Model support is currently limited to `Qwen2`, `Qwen2.5`, and `Qwen3.5`-style hybrid text models.

---

## 4. Recommendations: What to Incorporate vs. Reject

### Reject (Do Not Add Directly)
- **Do not** add `pocketrl` as a dependency to `pipecatapp` or `prompt_engineering`.
- **Do not** attempt to run `actgra` weight training on CPU nodes or low-VRAM legacy nodes.

### Incorporate (High-Value Ideas for Our Existing Stack)
1. **Group-Centered Relative Advantage Scoring (`Dr. GRPO` pattern) in `prompt_engineering/evolve.py` & `AutoresearchTool`:**
   - Instead of binary pass/fail or raw uncalibrated scores, sample $G$ candidate prompt/code mutations per evaluation task and compute centered advantages $A_i = r_i - \bar{r}$ (without dividing by standard deviation, avoiding difficulty-bias distortion). Use $A_i$ to weight archive promotion and mutation selection.
2. **Unified Finite-Score Reward Contract (`score_batch` pattern from `pocketrl/rewards.py`):**
   - Standardize evaluators across `prompt_engineering/evaluator.py` and `AutoresearchTool` around a simple `reward(prompts, completions, **metadata) -> list[float]` interface with strict length and `math.isfinite` validation. This also aligns cleanly with our planned `Agent Lightning` trace/reward integration (`docs/analysis/AGENT_LIGHTNING_ANALYSIS.md`).
3. **Capped Off-Policy Drift Weighting (`clamp(max=2.0)` mindset):**
   - When replaying historical traces from `pmm_memory.db` or `reflection/` failure logs to evolve prompts or distill routing rules, cap the influence of older traces so prompt evolution does not overfit to stale tool schemas or deprecated node types.
4. **Optional Future Path (Isolated Nomad Batch Job):**
   - If the cluster later acquires a dedicated ≥ 24–32 GiB VRAM GPU node, `pocketrl` can be packaged in an isolated container and triggered as an **offline Nomad batch job** (similar to `llamacpp-batch`) to RLVR-tune a small local 1.5B–7B coding/routing model on verified `pytest` / `AutoresearchTool` pass/fail datasets, then export the checkpoint back to GGUF for `llama-server`.

---

## 5. Offline Model Training on Our Memory & Reflections Corpus

**Short Answer:** **Yes**, offline training on our memory and reflections corpus is feasible and aligns with our architecture ([ARCHITECTURE.md](../manual/ARCHITECTURE.md)), **provided** it runs as an isolated **Nomad batch job** (never inside `pipecatapp` Level 1) and separates **SFT/DPO** from **RLVR (`pocketrl`)** based on what the data actually supports.

### 5.1 Two Training Regimes Mapped to Our Corpus

| Corpus Source | Data Shape | Best Training Regime | Why |
| :--- | :--- | :--- | :--- |
| **`pmm_memory.db` / `memory_service`** (successful conversations, tool calls) | `(context, tool_call / response)` | **QLoRA SFT / DPO** | Conversational/memory logs lack deterministic unit-test verifiers; SFT/DPO distills good trajectories (and chosen-vs-rejected pairs) into small local models (`LFM2.5-1.2B` / `Qwen2.5-1.5B`) at 6–12 GiB VRAM. |
| **`.jules/memory.md` & `AGENTS.md` promoted lessons** | Rules, invariants, known failure fixes | **Prompt / RAG + Synthetic SFT** | Better kept in system prompts / RAG for fast iteration, or converted into synthetic QA/DPO pairs for weight distillation. |
| **`reflection/adaptation_manager.py`** (failure diagnostics + generated YAML test cases) | `(diagnostic_input, expected_outcome)` | **RLVR (`pocketrl`) or Rejection-Sampled SFT** | Has a concrete expected outcome (`action_not_equals: error`, schema validation), making it verifiable. |
| **`AutoresearchTool` & `pytest` / `ansible-lint` runs** | `(task, patch, exit_code == 0)` | **RLVR (`pocketrl`)** | Deterministic, sandbox-executable binary reward (`exit_code == 0`), ideal for RLVR if a ≥ 16–24 GiB VRAM BF16 GPU is available. |

### 5.2 Proposed Offline Pipeline (Nomad Batch Job)

1. **Curate & Filter (Export Stage):** Query `pmm_memory.db`, `reflection/` logs, and `AutoresearchTool` commits, keeping **only** entries with `verified == True` / `exit_code == 0` and matching current tool schemas.
2. **Train Out-of-Process (Nomad Batch Stage):**
   - Run **QLoRA SFT/DPO** (for general memory/reflection distillation) or **`pocketrl` ActGRA** (for verifiable coding/ops subsets on a ≥ 16–24 GiB VRAM node).
   - Mix in 10–20% general instruction-following anchor data to prevent catastrophic forgetting.
3. **Evaluation Gate (`prompt_engineering/evaluator.py`):** Score the new checkpoint against a held-out regression suite (tool-calling accuracy, YAML/JSON validity, `pytest` pass rate). Reject automatically if it regresses below baseline.
4. **Quantize & Promote:** Convert the passing checkpoint to `GGUF` (`Q4_K_M`) and deploy to `smol-agent-server` / `llama-server` via Consul/Nomad.

### 5.3 Skeptic Guardrails (Failure Modes to Prevent)

- **Self-Poisoning / Model Collapse:** `pmm_memory.db` and `startup.log` contain failed workflows, deprecated node names (e.g., `ConsulServiceDiscoveryNode` errors), and hallucinated tool calls. Training on uncurated memory will permanently bake those bugs into the weights. **Rule:** Never train on raw logs; require an explicit verification or human/test-oracle pass flag.
- **Tool-Schema Drift:** Agent tool signatures and workflow YAML schemas evolve over time. Stale trajectories from weeks ago teach the model invalid tool arguments. **Rule:** Tag exported training rows with schema/git commit hashes and drop or down-weight stale schemas.
- **RLVR Compute Reality:** `pocketrl` still requires BF16 weights and ≥ 15.8 GiB VRAM for 1.5B (22.5 GiB for 7B). On legacy/low-VRAM nodes, **QLoRA SFT/DPO** (followed by GGUF export) is the practical path; reserve `pocketrl` for verifiable tasks once a ≥ 24 GiB VRAM GPU node is available.

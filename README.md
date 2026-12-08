<div align="center">

# hermes-reflexion

**Catch ungrounded claims before they reach your users — and teach your Hermes AI agent not to repeat the same mistake twice in a conversation.**

[![arXiv Reflexion](https://img.shields.io/badge/arXiv-2303.11366%20(Reflexion)-b31b1b?style=for-the-badge&logo=arxiv&logoColor=white)](https://arxiv.org/abs/2303.11366)
[![NeurIPS 2023](https://img.shields.io/badge/NeurIPS-2023-7c3aed?style=for-the-badge)](https://arxiv.org/abs/2303.11366)
[![Hermes Agent Plugin](https://img.shields.io/badge/Hermes%20Agent-Plugin-6366f1?style=for-the-badge)](https://github.com/NousResearch/hermes-agent)
[![Zero Core Fork](https://img.shields.io/badge/Hermes%20Core-Vanilla%20Compatible-2ea44f?style=for-the-badge)](https://github.com/NousResearch/hermes-agent)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776ab?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Host Isolation Safe](https://img.shields.io/badge/Plugin%20Isolation-Host%20Safe-0ea5e9?style=for-the-badge)](https://github.com/NousResearch/hermes-agent)
[![Zero-PII Telemetry](https://img.shields.io/badge/Telemetry-Zero--PII%20KPIs-14b8a6?style=for-the-badge)](./docs/IMPLEMENTATION_PLAN.md#6-zero-piiphi-logging-partition-complete-kpis--iteration-timing-p0-4-p1-1-p1-d)
[![Plan Status](https://img.shields.io/badge/Architecture-Reviewed%20%26%20Finalized-d97706?style=for-the-badge)](./docs/IMPLEMENTATION_PLAN.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-f59e0b?style=for-the-badge)](./LICENSE)

</div>

---

## What Does This Plugin Do? (In Plain English)

Tool-using AI agents like **Hermes Agent** don't just chat — they run shell commands, query APIs, read files, search the web, and call MCP tools across **Telegram, WhatsApp, Discord, Slack, TUI, CLI, and HTTP APIs**.

**Even strong frontier models regularly slip up between running a tool and writing their final reply:**
- **Phantom successes:** A command or API call quietly fails partway through a turn, yet the agent confidently replies *"All set — I updated the service!"* without mentioning the error.
- **Misquoted numbers & facts:** A tool returns `42` active records or a specific file state, and the agent summarizes `17` — or attributes a quote, file path, or URL to a tool run that never returned it.
- **Poisoned chat history:** Once an ungrounded claim lands in your session database (`state.db`), the agent treats its own mistake as ground truth on the very next turn.
- **Repeating the same blunder:** Without short-term verbal memory of *why* a turn went wrong, the agent makes the exact same tool or formatting mistake two messages later.

### Why "Just Ask the LLM to Critique Itself" Doesn't Work

Simply prompting an LLM after every turn to *"review your answer and fix any mistakes"* often **makes accuracy worse**. As Google DeepMind & UIUC researchers proved in [*Large Language Models Cannot Self-Correct Reasoning Yet* (ICLR 2024)](https://arxiv.org/abs/2310.01798), unguided self-critique second-guesses right answers into wrong ones, doubles latency on casual chat, and burns tokens with nothing objective to check against.

### How `hermes-reflexion` Solves It For Real

**`hermes-reflexion` brings the NeurIPS 2023 [Reflexion](https://arxiv.org/abs/2303.11366) framework to Hermes Agent — anchored strictly to hard turn evidence:**

1. **Passive Evidence Ledger ($\mathcal{E}_t$):** Quietly records what *actually* happened during the turn — every tool call, exit code, error status, retrieved excerpt, and machine-checkable prompt constraint. Pure chitchat turns with no evidence bypass verification in **< 0.5 ms** at **0 token cost**.
2. **Two-Tier Generic Grounding Verifier ($M_e$):** Checks the draft reply against $\mathcal{E}_t$ using fast `< 2 ms` structural checks (Tier 1) plus a schema-typed atomic claim-vs-evidence judge (Tier 2). It never nitpicks tone or style — it only flags **contradicted facts**, **fabricated tool outputs**, **masked tool failures**, or **broken structural constraints** (like malformed requested JSON).
3. **Monotonic Patching Before Transcript Save ($M_{sr}$):** When a reply is flagged, `hermes-reflexion` rewrites *only* the ungrounded claims using facts strictly present in $\mathcal{E}_t$, **re-verifies the patch** so a bad fix can never make an answer worse, and intercepts *before* Hermes commits the turn to SQLite `state.db` — reconciling cleanly across Telegram, WhatsApp, TUI, CLI, and HTTP/SSE.
4. **Episodic Verbal Reinforcement Memory ($\text{mem}, \Omega \le 3$):** Distills each caught mistake into a short, privacy-scrubbed lesson (*"what went wrong + what to verify next time"*) and injects the last $\Omega = 3$ session lessons into future turns **without touching the cached system prompt** (preserving **100% KV-cache hits**).
5. **Production-Grade KPI & Latency Logs:** Reports `evaluated`, `flagged`, `patched`, `reflected_only`, `rejected`, and `timeouts` alongside exact per-stage and per-iteration millisecond timings (`tier1_ms`, `verifier_ms`, `iter_ms=[...]`, `total_ms`) with **zero raw PII, prompts, or URLs in logs**.

---

## How It Works

```mermaid
flowchart LR
    A["1. Turn Start (pre_llm_call)<br/>Inject ≤ Ω verbal lessons<br/>via KV-cache-safe api_content"] --> B["2. Live Tool Loop<br/>Capture redacted Evidence Ledger E_t<br/>(exit codes, errors, tool excerpts)"]
    B --> C{"3. Tier-0 Fast Gate<br/>(< 0.5 ms, 0 tokens)"}
    C -- "Chitchat / Silence" --> D["Instant Pass-Through<br/>(0 ms added latency)"]
    C -- "Evidence Present" --> E["4. Grounding Verifier M_e<br/>Tier-1 Structural + Tier-2 Claim Judge"]
    E -- "Grounded" --> F["Deliver Clean Reply<br/>Record KPI & ms timings"]
    E -- "Contradiction / Fabrication" --> G["5. Self-Reflection M_sr<br/>Draft Patch ŷ_t + Verbal Lesson r_t"]
    G --> H{"6. Monotonic<br/>Re-Verification Gate"}
    H -- "Verified & Safe" --> I["Patch Reply Across Surface + state.db<br/>Store sanitized r_t in mem (Ω ≤ 3)"]
    H -- "Rejected / Timeout" --> J["Fail-Open Safely to Original<br/>Log Warning KPI + iter_ms"]
```

---

## Seamless Remediation Across Every Hermes Interface

Because `hermes-reflexion` hooks Hermes's pre-persistence `transform_llm_output` seam (plus `pre_verify` for in-turn coding retries), both your users **and** your SQLite session transcript receive the corrected answer — tailored to how each interface actually delivers messages:

| Surface | Default `reconcile` Mode *(0 ms streaming delay on clean turns)* | Strict `hold` Mode *(Zero-leak pre-delivery gate)* |
| :--- | :--- | :--- |
| **Telegram, Discord, Slack, Matrix, Mattermost, Google Chat** | Non-streaming (Hermes default): sends **only** the single patched message.<br>Live streaming enabled: **edits the streamed bubble in place** (with automatic single-bubble length guard `SAFE_RECONCILE_EDIT_CHARS` preventing multi-bubble split duplication or Slack/Google Chat truncation). | Shows typing indicator while verifying, then sends the verified/patched reply once at any length. |
| **WhatsApp (Baileys & Cloud API)** | Non-streaming (default / Cloud API): sends **one** clean patched message.<br>Baileys streaming: overwrites the bubble in place via `edit_message`. | Typing presence runs; delivers single clean message — zero mobile notification spam. |
| **Signal, SMS (Twilio), Email, iMessage (BlueBubbles / Photon)** | Non-editable channels never stream partial drafts in Hermes — the single outbound message is already verified and patched before sending. | Identical: single verified outbound send, zero double-SMS or email noise. |
| **Ink TUI, Electron Desktop, Browser WebApp, ACP IDEs** | Streams live tokens at full speed; if patched, `message.complete` (`response_transformed: true`) **replaces the assistant bubble in place**. | Holds `message.delta` frames and renders the verified reply cleanly on completion. |
| **Classic Terminal CLI (`hermes` / `hermes -Q`)** | `hermes -Q` prints once cleanly; interactive REPL prints a clearly marked `[Response transformed]` block (or opt-in correction footer) below scrollback. | Suppresses scrollback streaming and renders a single clean Rich reply box. |
| **HTTP OpenAI Server (`/v1/chat/completions`, `/v1/responses`, `/v1/runs`)** | `stream=false` returns **100% clean patched JSON**; `/v1/responses` & `/v1/runs` SSE emit authoritative patched `completed` payloads; `/v1/chat/completions?stream=true` appends the transformed correction chunk before `[DONE]`. | Keeps the SSE connection open and emits **only** the verified/patched chunks before `[DONE]`. |
| **Cron Jobs & Inbound Webhooks** | Runs before target delivery; scheduled reports and GitHub/chat webhooks deliver **only** verified output while preserving `[SILENT]` / `NO_REPLY` sentinels. | Identical. |

Need **0 ms foreground LLM latency** even on tool-heavy turns, or want a **shadow rollout** first? Switch `stream_mode` to **`async_audit`** (runs verification & verbal memory learning on a background worker after delivery) or **`observe_only`** (logs KPIs and builds episodic memory without touching replies).

---

## How `hermes-reflexion` Pairs With `hermes-sim-guard`

`hermes-reflexion` and [`hermes-sim-guard`](https://github.com/tsella/hermes-sim-guard) are complementary plugins operating on two completely different time horizons — designed to run side-by-side in the same Hermes profile:

| Dimension | `hermes-reflexion` *(This Repo)* | `hermes-sim-guard` *(SIM + GUARD)* |
| :--- | :--- | :--- |
| **Time Horizon** | **Immediate (Turn $t$ + next $\Omega = 3$ session turns)** | **Long-Term (20-turn epochs across sessions & model upgrades)** |
| **What It Protects** | **Live assistant answers** & within-session episodic focus | **Reusable `SKILL.md` playbooks** & background skill curation |
| **Core Mechanism** | Evidence-Ledger Grounding Verifier ($M_e$) + Post-Turn Patching ($M_{sr}$) + Session Verbal Memory ($\text{mem}$) | Root-Cause Skill Ledger (SIM) + Directional Regret Ranking & Soft-HURT Auto-Rollback (GUARD) |
| **Hermes Core Requirement** | Runs on **vanilla `hermes-agent` `main`** (zero core PR needed) | Uses `pre/post_background_review` & `pre_curator_run` lifecycle hooks |

---

## The Research Behind This Plugin

### *Reflexion: Language Agents with Verbal Reinforcement Learning* (NeurIPS 2023)
- **Paper:** [arXiv:2303.11366](https://arxiv.org/abs/2303.11366)
- **Authors:** **Noah Shinn**, **Federico Cassano**, **Edward Berman**, **Ashwin Gopinath**, **Karthik Narasimhan**, and **Shunyu Yao** *(Northeastern University, MIT, Princeton University)*
- **Core Idea:** Traditional reinforcement learning updates model weights using scalar rewards over thousands of episodes — impractical for live black-box or API-hosted LLMs. **Reflexion** replaces weight updates with **linguistic feedback ("semantic gradients")**: an **Actor** ($M_a$) executes a trajectory, an **Evaluator** ($M_e$) grades it against grounded task signals, and a **Self-Reflection** module ($M_{sr}$) diagnoses *what went wrong and how to act differently*, storing concise natural-language lessons in a bounded **episodic memory buffer** ($\text{mem}$, sliding window $\Omega \in [1, 3]$) injected into subsequent trials (reaching **91% pass@1** on HumanEval vs. 80% baseline GPT-4).

### *Large Language Models Cannot Self-Correct Reasoning Yet* (ICLR 2024)
- **Paper:** [arXiv:2310.01798](https://arxiv.org/abs/2310.01798) — Jie Huang et al. *(Google DeepMind, UIUC)*
- **Why It Matters Here:** Proves that Reflexion's gains come from **external/grounded evaluation signals**, whereas ungrounded "intrinsic self-correction" degrades performance. `hermes-reflexion` operationalizes this directly by gating verification on concrete tool/constraint evidence ($\mathcal{E}_t$) and enforcing a monotonic re-verification gate on every candidate patch.

---

## Production KPIs & Iteration Latency Telemetry (Zero-PII by Design)

`hermes-reflexion` reports structured operational metrics into Hermes logs (`agent.log` / `gateway.log` / `errors.log`) and a cross-process locked snapshot (`kpi_snapshot.json` + rotating `telemetry.jsonl`) — **never logging raw prompts, user content, tool payloads, URLs, or secrets at any log level**:

- **Closed Turn-Outcome KPIs:**
  - `evaluated` — eligible evidence-bearing turns checked by $M_e$
  - `flagged` — turns where Tier-1 or Tier-2 caught a grounding contradiction, fabrication, masked tool error, or broken format constraint
  - `patched` — flagged turns repaired before delivery (via `transform_llm_output` rewrite or `pre_verify` coding retry) and cleared by the monotonic gate
  - `reflected_only` — flagged turns where a verbal lesson $r_t$ was saved without rewriting live text (`observe_only`, `async_audit`, or multi-bubble `SPLIT_EDIT_GUARD`)
  - `rejected` — candidate patches blocked by the monotonic re-verification gate (failing open safely so answers never regress)
  - `timeouts` — turns hitting the plugin's hard internal wall-clock budget (failing open cleanly well below Hermes's 30s hook cap, backed by a 3-strike 60s circuit breaker)
- **Clear Per-Iteration & Per-Stage Timing (`ms`):**
  - Every turn tracks `tier1_ms`, `verifier_ms`, `iter_ms=[iter1_ms, ...]` (per-iteration reflection + re-verification cost), and `total_ms`, plus rolling `mean`, `p50`, `p95`, and `max` latency percentiles via `/hermes-reflexion-stats` and `hermes reflexion-stats`.

**Example Structured Log Output (`WARNING` on actionable intervention, `INFO` on periodic rollup):**
```text
WARNING hermes_reflexion: event=turn_reflexion outcome=patched platform=telegram codes=EVIDENCE_CONTRADICTION iters=1 tier1_ms=0.41 verifier_ms=612.10 iter_ms=[784.35] total_ms=1396.86 kpis={evaluated:42,flagged:5,patched:4,reflected_only:0,rejected:1,timeouts:0,errors:0}
INFO hermes_reflexion: event=kpi_rollup window=50 kpis={evaluated:50,clean:43,flagged:6,patched:5,reflected_only:0,rejected:1,timeouts:1,errors:0,skipped:118} latency_ms={mean:142.30,p50:0.65,p95:1410.20,max:2180.40,mean_iter:812.15}
```

---

## Architecture & Implementation Plan

> **Current Status:** Adversarially reviewed (`3` passes → **`CLEAN: 0 P0, 0 P1, 0 P2`**) against `NousResearch/hermes-agent` (`upstream/main`) and ready for Wave-1/Wave-2 implementation.

Read the complete technical specification, `pushback` feasibility analysis, cross-interface delivery proofs, threat model (prompt-injection & host-isolated secret redaction), closed 8-state KPI algebra, and wave execution plan in:

- **[`docs/IMPLEMENTATION_PLAN.md`](./docs/IMPLEMENTATION_PLAN.md)**

### Planned Configuration Preview (`~/.hermes/config.yaml`)

```yaml
plugins:
  enabled:
    - hermes-reflexion
  entries:
    hermes-reflexion:
      # Optional: let reflexion_verifier & reflexion_reflector inherit a custom auxiliary.background_review route
      llm:
        allow_task_override: true
      settings:
        stream_mode: reconcile            # "reconcile" (default), "hold", "observe_only", or "async_audit"
        enable_llm_verifier: true         # Tier-2 atomic claim-vs-evidence judge (false = 0-token Tier-1 only)
        enable_in_turn_pre_verify: true   # In-turn Actor retry on file-editing coding turns
        max_reflexion_iterations: 1       # Bounded M_sr patch + re-verify iterations (1 or 2)
        total_budget_ms: 8000             # Hard wall-clock deadline per turn
        memory_window_omega: 3            # Shinn et al. sliding episodic memory buffer Ω (0..5)
        cross_session_memory: false       # Session-isolated by default against cross-user poisoning
        kpi_log_interval_turns: 25        # Low-volume INFO KPI rollup cadence

# Optional: route verification & reflection to fast, low-cost auxiliary models
auxiliary:
  reflexion_verifier:
    provider: auto
    model: ""
  reflexion_reflector:
    provider: auto
    model: ""
```

---

## Discovery Categories (GitHub Topics)

`reflexion` · `verbal-reinforcement-learning` · `hermes-agent` · `hermes-plugin` · `ai-agents` · `llm-agents` · `hallucination-detection` · `grounding-verification` · `fact-checking` · `self-correction` · `episodic-memory` · `agent-memory` · `guardrails` · `llm-evaluation` · `observability` · `telemetry` · `self-improving-agents` · `agent-harness` · `arxiv` · `python`

---

## Citations

```bibtex
@inproceedings{shinn2023reflexion,
  title     = {Reflexion: Language Agents with Verbal Reinforcement Learning},
  author    = {Shinn, Noah and Cassano, Federico and Berman, Edward and Gopinath, Ashwin and Narasimhan, Karthik and Yao, Shunyu},
  booktitle = {Advances in Neural Information Processing Systems (NeurIPS)},
  volume    = {36},
  year      = {2023},
  url       = {https://arxiv.org/abs/2303.11366}
}

@inproceedings{huang2024selfcorrect,
  title     = {Large Language Models Cannot Self-Correct Reasoning Yet},
  author    = {Huang, Jie and Chen, Xinyun and Mishra, Swaroop and Zheng, Huaixiu Steven and Yu, Adams Wei and Song, Xinying and Zhou, Denny},
  booktitle = {International Conference on Learning Representations (ICLR)},
  year      = {2024},
  url       = {https://arxiv.org/abs/2310.01798}
}
```

## License

MIT — see [LICENSE](./LICENSE).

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
[![Version 0.3.1](https://img.shields.io/badge/Version-0.3.1-d97706?style=for-the-badge)](./CHANGELOG.md)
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

1. **Passive Evidence Ledger ($\mathcal{E}_t$):** Quietly records both **turn-start grounding** (`@file`/`@folder`/`@url`/`@diff`/`@staged`/`@git` references, context warnings, gateway quoted replies, inlined text attachments, vision/media notes, external RAG `<memory-context>` prefetch, and bounded prior-turn tool outputs) and **live turn evidence** (every tool call, exit code, error status, retrieved excerpt, and machine-checkable prompt constraint). Pure chitchat turns with no grounding or tool evidence bypass verification in **< 0.5 ms** at **0 token cost**.
2. **Two-Tier Generic Grounding Verifier ($M_e$):** Checks the draft reply against $\mathcal{E}_t$ using fast `< 2 ms` structural checks (Tier 1) plus a schema-typed atomic claim-vs-evidence judge (Tier 2). It never nitpicks tone or style — it only flags **contradicted facts**, **fabricated tool outputs**, **masked tool failures**, or **broken structural constraints** (like malformed requested JSON).
3. **Monotonic Patching Before Transcript Save ($M_{sr}$):** When a reply is flagged, `hermes-reflexion` rewrites *only* the ungrounded claims using facts strictly present in $\mathcal{E}_t$, **re-verifies the patch** so a bad fix can never make an answer worse, and intercepts *before* Hermes commits the turn to SQLite `state.db` — reconciling cleanly across Telegram, WhatsApp, TUI, CLI, and HTTP/SSE.
4. **Episodic Verbal Reinforcement Memory ($\text{mem}, \Omega \le 3$):** Distills each caught mistake into a short, privacy-scrubbed lesson (*"what went wrong + what to verify next time"*) and injects the last $\Omega = 3$ session lessons into future turns **without touching the cached system prompt** (preserving **100% KV-cache hits**).
5. **Production-Grade KPI & Latency Logs:** Reports `evaluated`, `flagged`, `patched`, `reflected_only`, `rejected`, and `timeouts` alongside exact per-stage and per-iteration millisecond timings (`tier1_ms`, `verifier_ms`, `iter_ms=[...]`, `total_ms`) with **zero raw PII, prompts, or URLs in logs**.

---

## How It Works

```mermaid
flowchart LR
    A["1. Turn Start (pre_llm_call)<br/>Inject ≤ Ω verbal lessons &amp; capture<br/>turn-start grounding (@-refs, RAG, prior tools)"] --> B["2. Live Tool Loop<br/>Capture redacted Evidence Ledger E_t<br/>(exit codes, errors, tool excerpts)"]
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

Need **0 ms foreground LLM latency** out of the box, pre-persistence foreground patching, or a **shadow rollout**? Choose the `stream_mode` that fits your surface:
- **`async_edit` *(Default)*** — delivers the reply immediately (`0 ms` foreground delay on live gateway chats), runs full verification and patching on a background worker (`async_reflector_timeout_ms: 10000`, up to `24s` background budget), and corrects **only** hard `EVIDENCE_CONTRADICTION` findings:
  - **With the vendored Hermes core inline-edit patch applied (`scripts/apply_core_patch.sh`):** rewrites the persisted SQLite `state.db` row (stripping the display-only `♻️ corrected[ in Nms]` marker) and **edits all delivered reply segments in place** (`ASYNC_EDIT_IN_PLACE` + `ASYNC_EDIT_PERSISTED`) across both in-process and `plugins.isolation: host` modes, automatically falling back to a decorated follow-up bubble on non-editable surfaces like Signal/SMS/Email.
  - **On vanilla unpatched `hermes-agent`:** works with zero core fork required by posting a concise decorated follow-up correction after delivery (`✏️ Correction to my previous message: …`) via the gateway adapter's non-blocking dual-latch post-delivery callback or an ordering timer fallback.
  - **Automatic CLI / oneshot fallback:** classic terminal CLI (`hermes`), single-query (`hermes -Q`), and gateway-less turns automatically run synchronous pre-persistence **`reconcile`** mode so terminal output and `state.db` are verified before exit.
- **`reconcile`** — runs synchronous pre-persistence verification inside `transform_llm_output` (`0 ms` streaming start delay on clean turns; reconciles streamed bubbles in place within `SAFE_RECONCILE_EDIT_CHARS`).
- **`hold`** — holds streaming until verification completes (`hold_stream=True`) for strict zero-leak pre-delivery gating.
- **`async_audit`** — runs verification and episodic verbal memory learning on a background worker after delivery without altering or following up on replies.
- **`observe_only`** — runs foreground verification, logs KPIs, and builds episodic memory without touching replies.

---

## Installation & Quick Start

### Prerequisites
- **[Hermes Agent](https://github.com/NousResearch/hermes-agent)** (`main`, Python `3.11+`). Runs on vanilla `hermes-agent` with **zero core fork**, **zero external pip packages** (Python stdlib only), and full **`plugins.isolation: host`** compatibility.

### 1. Install the Plugin
Install using Hermes's native plugin manager:

```bash
hermes plugins install https://github.com/tsella/hermes-reflexion.git
```

### 1b. *(Optional, Recommended)* Apply the Hermes Core Inline-Edit & Turn-Start Grounding Patches
`hermes-reflexion` runs out-of-the-box on vanilla `hermes-agent` (using post-delivery follow-up correction bubbles in `async_edit` mode and inline extraction of `@`-references, quoted replies, inlined attachments, media notes, and `<memory-context>` blocks). Applying the vendored 2-patch core series upgrades your checkout atomically with:
- **`patches/0001-hermes-core-plugin-edit-message.patch`:** In-place multi-segment message editing (`PluginContext.edit_reply`) plus marker-free SQLite `state.db` transcript rewriting (`PluginContext.update_assistant_message`).
- **`patches/0002-hermes-core-turn-grounding.patch`:** Authoritative, secret-redacted `turn_grounding` extraction (`agent/turn_grounding.py`) supplying `@`-references, context warnings, gateway attachments/quoted replies, external `MemoryProvider` / RAG prefetch (`<memory-context>`), and bounded prior-turn `role="tool"` outputs directly to `pre_verify`, `transform_llm_output`, and `post_llm_call` without serializing `conversation_history` over `plugins.isolation: host` IPC.

```bash
~/.hermes/plugins/hermes-reflexion/scripts/apply_core_patch.sh --check --hermes-dir ~/.hermes/hermes-agent
~/.hermes/plugins/hermes-reflexion/scripts/apply_core_patch.sh --apply --hermes-dir ~/.hermes/hermes-agent
# Revert both patches cleanly at any time:
~/.hermes/plugins/hermes-reflexion/scripts/apply_core_patch.sh --reverse --hermes-dir ~/.hermes/hermes-agent
```

### 2. Enable & Configure in `~/.hermes/config.yaml`

```bash
hermes plugins enable hermes-reflexion
```

Or configure directly in `~/.hermes/config.yaml`:

```yaml
plugins:
  enabled:
    - hermes-reflexion
  entries:
    hermes-reflexion:
      # Tip: set allow_task_override: true so reflexion_verifier and reflexion_reflector
      # can route through dedicated auxiliary model slots (or inherit auxiliary.background_review).
      llm:
        allow_task_override: true
      settings:
        stream_mode: async_edit           # "async_edit" (default), "reconcile", "hold", "observe_only", or "async_audit"
        enable_llm_verifier: true         # Tier-2 atomic claim-vs-evidence judge (false = 0-token Tier-1 only)
        enable_in_turn_pre_verify: true   # In-turn Actor retry on file-editing coding turns
        verify_turn_grounding: true       # Verify zero-tool factual claims against @-refs, attachments, RAG & prior tools
        prior_tool_grounding_turns: 2     # Bounded lookback window for prior-turn role="tool" outputs (0..3, with patch 0002)
        max_reflexion_iterations: 1       # Bounded M_sr patch + re-verify iterations (1 or 2)
        total_budget_ms: 12000            # Hard foreground wall-clock deadline per turn (< 0.5 * 30s hook cap)
        verifier_timeout_ms: 6000         # Per-call Tier-2 reflexion_verifier deadline
        reflector_timeout_ms: 6500        # Per-call foreground M_sr reflexion_reflector deadline
        async_reflector_timeout_ms: 10000 # Per-call background async_audit / async_edit reflector deadline
        memory_window_omega: 3            # Shinn et al. sliding episodic memory buffer Ω (0..5)
        cross_session_memory: false       # Session-isolated by default against cross-user poisoning
        kpi_log_interval_turns: 25        # Low-volume INFO KPI rollup cadence

# Optional: pin dedicated fast models or override out-of-the-box reasoning_effort defaults
# (reflexion_verifier defaults to reasoning_effort: "none"; reflexion_reflector defaults to "low")
auxiliary:
  reflexion_verifier:
    provider: auto
    model: ""
  reflexion_reflector:
    provider: auto
    model: ""
```

#### Zero-Config Reasoning Models vs. Fast Auxiliary Routing (`auxiliary.reflexion_*`)

`hermes-reflexion` works reliably out-of-the-box under **zero-config defaults** (`hermes plugins enable hermes-reflexion` with no custom settings) even when your main session model is a frontier reasoning model (`o3`, `claude-sonnet-4-6` with extended thinking, `gemini-2.5-pro`, `deepseek-r1`, `qwen3`):
- **Asymmetric Auxiliary `reasoning_effort` Defaults (`v0.1.4`+):** At load time, `hermes-reflexion` registers task-tuned defaults directly on its auxiliary slots (`inherit_from="background_review"`):
  - `reflexion_verifier` ($M_e$): `reasoning_effort: "none"` — disables unnecessary chain-of-thought overhead on structured claim-vs-evidence classification (automatically stepped up to `"low"` by Hermes's `auxiliary_reasoning_floor` on mandatory-reasoning endpoints that cannot disable thinking).
  - `reflexion_reflector` ($M_{sr}$): `reasoning_effort: "low"` — preserves concise causal synthesis for grounded patching and zero-PII episodic lessons without deep thinking latency.
- **Defense-in-Depth Headroom:** Compact violations-only schemas (`~12` output tokens on clean turns), reasoning-safe token budgets (`2,048..6,144` tokens), `<think>`-aware JSON recovery, and `12,000 ms` foreground / `24,000 ms` background turn deadlines protect mandatory-reasoning routes automatically.

For **sub-second verification latency and minimal auxiliary token cost**, you can also pin `auxiliary.reflexion_verifier` and `auxiliary.reflexion_reflector` in `~/.hermes/config.yaml` to dedicated fast flash/haiku/mini models or override `reasoning_effort` explicitly (`config.yaml` settings always win over plugin defaults; when pinning a dedicated `provider`/`model` route, Hermes resets inherited route fields as a unit to avoid cross-route leakage, so include `reasoning_effort` explicitly on pinned routes if you want to enforce `"none"` / `"low"` there too):

```yaml
auxiliary:
  reflexion_verifier:
    provider: openrouter                  # or openai, anthropic, google, auto
    model: google/gemini-2.5-flash        # e.g. gpt-4.1-mini, claude-haiku-4-5, gemini-2.5-flash
    reasoning_effort: none                # auto-route default: "none" (set explicitly on pinned routes)
  reflexion_reflector:
    provider: openrouter
    model: google/gemini-2.5-flash
    reasoning_effort: low                 # auto-route default: "low" (set explicitly on pinned routes)
```

> **Multi-Plugin `transform_llm_output` Note:** Hermes's `transform_llm_output` dispatcher uses **first-non-empty-string-wins** load-order precedence. `hermes-reflexion` returns `None` on every clean, skipped, or reflection-only turn so downstream output hooks continue unimpeded, and preserves all Hermes vault secrets plus sibling plugins' registered redaction patterns via parent-bridged `ctx.redact_text`. If you run multiple output-rewrite plugins, list them in `plugins.enabled` in your desired rewrite precedence order.

### 3. Inspect KPIs, Latency Percentiles & Episodic Memory

**Inside any Hermes session (`/hermes-reflexion-stats`):**
```text
/hermes-reflexion-stats
/hermes-reflexion-stats latency --window 50
/hermes-reflexion-stats reasons --platform telegram
/hermes-reflexion-stats memory
/hermes-reflexion-stats report --format md --export reflexion-report.md
```
*(In slash-command mode, `--export` is automatically confined inside `<plugin-data>/exports/`.)*

**From your shell (`hermes reflexion-stats` or standalone offline `reporter.py`):**
```bash
hermes reflexion-stats summary --window 50
hermes reflexion-stats latency --platform telegram
hermes reflexion-stats reasons --format json
hermes reflexion-stats memory
hermes reflexion-stats report --format md --export ./reflexion-report.md

# Standalone drop-in CLI (works offline against any profile's plugin-data directory)
python3 ~/.hermes/plugins/hermes-reflexion/reporter.py report \
  --data-dir ~/.hermes/plugin-data/hermes-reflexion
```

**Example `/hermes-reflexion-stats` Terminal Output:**
```text
Hermes Reflexion Telemetry (window W=50, platform=all)
======================================================

Closed 8-State KPI Partition [invariant=OK]:
  Cumulative : turns_seen=168 (evaluated=50, skipped=118 [70.2%])
               clean=43 (86.0%) | flagged=6 (12.0%) -> patched=5 (83.3%), reflected_only=0, rejected=1
               timeouts=1 (verifier=1, reflector=0) | errors=0 (verifier=0, reflector=0)
  Window W=50: turns_seen=50 (evaluated=50, skipped=0) | clean=43 (86.0%) | flagged=6 (12.0%) | patched=5 | timeouts=1 | errors=0

Stage & Iteration Latency (last W=50 evaluated turns, samples=50):
  total_ms   : mean=142.30 ms | p50=0.65 ms | p95=1410.20 ms | max=2180.40 ms (n=50)
  tier1_ms   : mean=0.42 ms | p50=0.39 ms | p95=0.88 ms | max=1.45 ms (n=50)
  verifier_ms: mean=118.10 ms | p50=0.00 ms | p95=645.50 ms | max=890.20 ms (n=50)
  iter_ms    : mean=812.15 ms | p50=784.35 ms | p95=1120.40 ms | max=1290.20 ms (n=6)
  aux_tokens_total=14820 | aux_stage_timeouts_total=0 | pre_verify_nudges_total=1

Episodic Verbal Memory Store (zero-PII counts):
  active_buckets=4 | active_lessons=7 | expired_lessons=0
  active_lessons_by_reason_code:
    - EVIDENCE_CONTRADICTION: 4
    - OMITTED_TOOL_FAILURE: 3
```

---

## Configuration Reference

Configure under `plugins.entries.hermes-reflexion.settings` in `~/.hermes/config.yaml`:

| Key | Type | Default | Bounds / Allowed Values | Description |
| :--- | :--- | :--- | :--- | :--- |
| `stream_mode` | `str` | `async_edit` | `reconcile` \| `hold` \| `observe_only` \| `async_audit` \| `async_edit` | `0 ms` foreground async in-place edit / follow-up correction on hard contradictions (`async_edit`, auto-degrading classic CLI & `oneshot` turns to `reconcile`) vs foreground streaming reconciliation (`reconcile`) vs strict pre-delivery hold (`hold`) vs shadow observation (`observe_only`) vs `0 ms` foreground async audit (`async_audit`). |
| `enable_llm_verifier` | `bool` | `true` | `true` \| `false` | Enables Tier-2 structured atomic claim-vs-evidence judge (`false` runs 0-token deterministic Tier-1 checks only). |
| `enable_in_turn_pre_verify` | `bool` | `true` | `true` \| `false` | Enables in-turn `pre_verify` Actor retry on coding or held file-edit turns in `reconcile` and `hold` modes (`attempt == 0`). |
| `max_reflexion_iterations` | `int` | `1` | `1..2` | Maximum $M_{sr}$ patch and monotonic re-verification iterations per flagged turn. |
| `min_tool_calls_for_llm` | `int` | `1` | `0..10` | Minimum tool calls in $\mathcal{E}_t$ required to trigger Tier-2 LLM verification unless a Tier-1 Risk Signal fired. |
| `verify_toolless_turns` | `bool` | `false` | `true` \| `false` | Verify turns with zero tool calls, zero turn-start grounding, and zero structural constraints (keep `false` to prevent ungrounded self-critique regressions). |
| `verify_turn_grounding` | `bool` | `true` | `true` \| `false` | Verify factual claims on zero-tool turns when turn-start grounding (`@-references`, context warnings, quoted replies, inlined attachments, vision/media notes, RAG `<memory-context>`, or bounded prior-turn tool outputs) is present while still fast-skipping pure chitchat acknowledgements. |
| `prior_tool_grounding_turns` | `int` | `2` | `0..3` | Number of immediately preceding user turns whose `role="tool"` outputs may seed turn-start grounding (`0` disables prior-turn tool lookback; populated authoritatively when core patch `0002` is applied). |
| `flag_confidence_threshold` | `float` | `0.75` | `0.50..0.99` | Minimum Tier-2 violation confidence required to flag a draft response. |
| `total_budget_ms` | `int` | `12000` | `1000..20000` | Hard per-turn foreground wall-clock budget in ms (clamped below `0.5 * hook_callback_timeout` whenever `hook_callback_timeout > 0`). |
| `verifier_timeout_ms` | `int` | `6000` | `500..15000` | Per-call wall-clock deadline in ms for `reflexion_verifier`. |
| `reflector_timeout_ms` | `int` | `6500` | `500..15000` | Per-call wall-clock deadline in ms for foreground `reflexion_reflector` calls. |
| `async_reflector_timeout_ms` | `int` | `10000` | `500..15000` | Per-call wall-clock deadline in ms for background `async_audit` and `async_edit` `reflexion_reflector` calls. |
| `memory_window_omega` | `int` | `3` | `0..5` | Shinn et al. sliding episodic verbal memory window $\Omega$ (`0` disables episodic injection). |
| `memory_ttl_hours` | `int` | `72` | `1..720` | Expiry horizon in hours for stored verbal reflection lessons. |
| `cross_session_memory` | `bool` | `false` | `true` \| `false` | `false` isolates episodic memory strictly per hashed `session_id`; `true` shares lessons per platform on single-user profiles. |
| `cli_stream_patch_style` | `str` | `replace` | `replace` \| `append_note` | Classic CLI interactive REPL patch style (`replace` keeps `state.db` pure; `append_note` appends a concise correction footer on REPL turns). |
| `kpi_log_interval_turns` | `int` | `25` | `0..1000` | Evaluated-turn cadence for low-volume `INFO` KPI rollup log lines (`0` disables periodic rollups). |
| `rolling_window` | `int` | `50` | `5..500` | Default rolling window $W$ for latency percentiles (`p50`/`p95`/`max`) and `/hermes-reflexion-stats`. |
| `evaluate_subagents` | `bool` | `false` | `true` \| `false` | Evaluate `delegate_task` child subagent turns instead of fast-skipping them. |
| `correction_show_latency` | `bool` | `true` | `true` \| `false` | Append elapsed reflector millisecond latency (`in <N>ms`) to the `async_edit` correction marker (`♻️ corrected`). |
| `correction_followup_template` | `str` | `"✏️ Correction to my previous message:\n\n{body}"` | String containing `{body}` | Template used to format `async_edit` follow-up correction messages (falls back to default if `{body}` is missing). |
| `correction_followup_delay_ms` | `int` | `2000` | `0..30000` | Non-blocking timer ordering delay in ms before direct-post fallback sends an `async_edit` follow-up when no adapter post-delivery slot is available. |
| `correction_scope` | `str` | `minimal` | `minimal` \| `full` | Scope of `async_edit` follow-up corrections (`minimal` = concise per-contradiction factual sentence(s) capped to `400` chars; `full` = entire grounded patched response). |
| `async_edit_max_age_ms` | `int` | `45000` | `1000..840000` | Maximum turn age in ms within which an `async_edit` follow-up correction may be sent before being suppressed as stale. |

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
  - `clean` — evaluated turns verified grounded on the first pass
  - `flagged` — turns where Tier-1 or Tier-2 caught a grounding contradiction, fabrication, masked tool error, or broken format constraint
  - `patched` — flagged turns repaired (via `transform_llm_output` rewrite, `pre_verify` coding retry, or confirmed `async_edit` in-place reply edit / follow-up delivery) and cleared by the monotonic gate
  - `reflected_only` — flagged turns where a verbal lesson $r_t$ was saved without live/follow-up user modification (`observe_only`, `async_audit`, multi-bubble `SPLIT_EDIT_GUARD`, or suppressed/undelivered `async_edit` turns)
  - `rejected` — candidate patches blocked by the monotonic re-verification gate (failing open safely so answers never regress)
  - `timeouts` — turns hitting the plugin's hard internal wall-clock budget (failing open cleanly well below Hermes's 30s hook cap, backed by a 3-strike 60s circuit breaker)
  - `errors` — auxiliary LLM or parse errors (failing open cleanly without raw exception leakage)
  - `skipped` — chitchat, silence markers, detached forks, and empty/aborted turns bypassed in `< 0.5 ms`
- **Clear Per-Iteration & Per-Stage Timing (`ms`):**
  - Every turn tracks `tier1_ms`, `verifier_ms`, `iter_ms=[iter1_ms, ...]` (per-iteration reflection + re-verification cost), and `total_ms`, plus rolling `mean`, `p50`, `p95`, and `max` latency percentiles via `/hermes-reflexion-stats` and `hermes reflexion-stats`.

**Example Structured Log Output (`WARNING` on actionable intervention, `INFO` on periodic rollup):**
```text
WARNING hermes_reflexion: event=turn_reflexion outcome=patched platform=telegram codes=EVIDENCE_CONTRADICTION iters=1 tier1_ms=0.41 verifier_ms=612.10 iter_ms=[784.35] total_ms=1396.86 kpis={evaluated:42,flagged:5,patched:4,reflected_only:0,rejected:1,timeouts:0,errors:0}
INFO hermes_reflexion: event=kpi_rollup window=50 kpis={evaluated:50,clean:43,flagged:6,patched:5,reflected_only:0,rejected:1,timeouts:1,errors:0,skipped:118} latency_ms={mean:142.30,p50:0.65,p95:1410.20,max:2180.40,mean_iter:812.15}
```

---

## Repository Structure

| File | Role |
| :--- | :--- |
| `plugin.yaml` | Manifest v2 metadata, 8 lifecycle hooks declaration, tags, and 25-key `config_schema` |
| `pyproject.toml` | Tooling-only `ruff` and `pytest` settings (zero `[project]`/`[build-system]` PM install hooks) |
| `__init__.py` | `register(ctx)` entrypoint: auxiliary slots, 8 narrow-signature hooks, `/hermes-reflexion-stats`, `hermes reflexion-stats` |
| `constants.py` | Tokenized timeouts, `SAFE_RECONCILE_EDIT_CHARS`, turn-start grounding caps, `async_edit` caps, closed 8-state KPI codes, silence markers, and JSON schemas |
| `config.py` | Frozen 25-field `ReflexionConfig`, `StreamingConfig`-aware gateway detector, and `2.0s` per-profile TTL cache |
| `storage.py` | Refcounted non-nested cross-process `fcntl.flock` / `msvcrt` `path_lock`, atomic `0o600` JSON writes, and crash-safe `5 MiB` rotating JSONL I/O |
| `evidence.py` | Multimodal `user_message` normalizer, vanilla inline turn-start grounding extractor, structural XML prompt fencing, local & parent-bridged redaction, compound POSIX `exit 1` & scoped retry recovery, `EvidenceLedger` |
| `llm_parse.py` | Two-stage `call_with_supported_kwargs` negotiation, RFC 8259 string-aware `<think>`/`</think>` stripper, and structured JSON recovery |
| `verifier.py` | `<reflexion-memory>` echo fence, `fail_open_return`, claim-bound zero-tool grounding gate, and Two-Tier Generic Grounding Verifier $M_e$ (Tier-0 / Tier-1 / Tier-2) |
| `reflector.py` | Self-Reflection & Patcher $M_{sr}$, per-contradiction `corrections` scrubber, `<think>` & `ctx.redact_text` egress redaction, `pre_verify` nudge, and Monotonic Gate (including `context_warning` shortening floor) |
| `episodic_memory.py` | Session-scoped $\Omega \le 3$ verbal memory store with parent-first redaction, cross-OS PII scrubber, and prompt-injection filter |
| `telemetry.py` | Atomic single-commit 8-state KPI partition engine, self-healing `kpi_snapshot.json` (`by_platform_meta`), and zero-PII `warn`-default structured logger |
| `reporter.py` | `_SilentArgumentParser`, sandboxed `0o700` `exports/` confinement, and side-effect-free Text / Markdown / JSON KPI & latency reporter |
| `async_delivery.py` | Unified `async_edit` Persist -> In-Place Edit -> Minimal Follow-Up pipeline, non-blocking `< 0.1 ms` dual-latch post-delivery callback, $O(K)$ end-anchored `strip_correction_marker`, `AsyncFollowupTicket`, and `threading.Timer` direct fallback |
| `runtime.py` | Bounded wall-clock LLM runner (`BoundedSemaphore(4)`), 3-strike circuit breaker, per-turn `effective_stream_mode` resolver, authoritative/inline turn-grounding seeding, and `async_edit`/`reconcile`/`hold`/`observe_only`/`async_audit` coordinator |
| `patches/0001-hermes-core-plugin-edit-message.patch` | Optional vendored Hermes core patch adding multi-segment `PluginContext.edit_reply`, SQLite `PluginContext.update_assistant_message`, and display-only `strip_correction_marker` |
| `patches/0002-hermes-core-turn-grounding.patch` | Optional vendored Hermes core patch adding `agent/turn_grounding.py` and bounded, redacted `turn_grounding` hook payloads (`@-refs`, context warnings, gateway attachments/quoted replies, RAG `<memory-context>`, and prior-turn tool outputs) |
| `scripts/apply_core_patch.sh` | Atomic multi-patch `--apply` / `--check` / `--reverse` helper script managing `0001` + `0002` cleanly across unpatched, `0001`-only, and fully patched checkouts |
| `CHANGELOG.md` | Versioned release history following Keep a Changelog and Semantic Versioning |
| `docs/IMPLEMENTATION_PLAN.md` | Deep-dive feasibility evaluation, cross-interface delivery proofs, threat model, and adversarial review ledger |
| `docs/ASYNC_EDIT_MODE_PLAN.md` | `async_edit` inline-edit core patch architecture, dual-latch post-delivery pipeline, and 4-pass adversarial verification record |
| `tests/` | 6-file hermetic test suite (`conftest.py`, `test_verifier_and_gate.py`, `test_episodic_security.py`, `test_interfaces_and_kpi.py`, `test_async_edit.py`, `test_hermes_integration.py`) |

---

## Running Tests & Validation

From your `hermes-agent` checkout:

```bash
scripts/run_tests.sh ~/.hermes/plugins/hermes-reflexion/tests -q
hermes plugins validate ~/.hermes/plugins/hermes-reflexion
```

For deep-dive architectural proofs, threat-model details, and the 3-pass adversarial review ledger (`0 P0, 0 P1, 0 P2`), see **[`docs/IMPLEMENTATION_PLAN.md`](./docs/IMPLEMENTATION_PLAN.md)** and **[`CHANGELOG.md`](./CHANGELOG.md)**.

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

MIT — see [LICENSE](./LICENSE). Release history: [CHANGELOG.md](./CHANGELOG.md).

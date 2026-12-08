| Version | Summary |
| :--- | :--- |
| `20261207.01` | Initial feasibility evaluation (`pushback`) and detailed Reflexion (`arXiv:2303.11366v4`) plugin implementation plan across Hermes hooks and delivery interfaces. |

# `hermes-reflexion` — Critical Feasibility Evaluation & Detailed Implementation Plan

> **Paper Foundation:** Noah Shinn, Federico Cassano, Edward Berman, Ashwin Gopinath, Karthik Narasimhan, and Shunyu Yao, *"Reflexion: Language Agents with Verbal Reinforcement Learning"* ([arXiv:2303.11366v4](https://arxiv.org/abs/2303.11366), NeurIPS 2023).  
> **Companion Empirical Guardrail:** Jie Huang et al., *"Large Language Models Cannot Self-Correct Reasoning Yet"* ([arXiv:2310.01798](https://arxiv.org/abs/2310.01798), ICLR 2024).  
> **Sibling Reference Plugin:** [`tsella/hermes-sim-guard`](https://github.com/tsella/hermes-sim-guard) (SIM `arXiv:2611.18856` + GUARD `arXiv:2611.23476`).  
> **Target Host:** [`NousResearch/hermes-agent`](https://github.com/NousResearch/hermes-agent) (Native Manifest v2 Plugin, **zero core fork required**, **`plugins.isolation: host` safe**).

---

## 1. Executive Verdict (`pushback` Evaluation)

**Verdict: SOUND FIT — on a strictly evidence-grounded boundary. (KILL naive ungrounded post-turn self-critique.)**

An unconditional "ask an LLM to critique and rewrite every assistant reply after every turn" plugin would **fail** in production and should be killed: as Huang et al. ([arXiv:2310.01798](https://arxiv.org/abs/2310.01798)) demonstrated, *intrinsic self-correction without external grounding feedback degrades accuracy* (flipping correct answers into hallucinated "fixes"), doubles latency, wastes tokens, and introduces streaming UX regressions.

Conversely, a **faithful Reflexion architecture**—where post-turn evaluation is anchored strictly to an **external Evidence Ledger ($\mathcal{E}_t$)** captured during the turn (tool outputs, exit codes, retrieved documents/search results, MCP responses, file reads, and explicit structural prompt constraints), paired with **monotonic patch re-verification** and a **bounded episodic verbal memory buffer ($\text{mem}, |\text{mem}| \le \Omega$)**—solves a concrete, unaddressed reliability gap in `hermes-agent` with **zero core modifications**.

### 1.1 Four-Axis `pushback` Check Against `hermes-agent` & `hermes-sim-guard`

| Check | Question Against Live Codebase | Findings & Evidence |
| :--- | :--- | :--- |
| **1. Simpler Baseline & Ecosystem Overlap** | Does `hermes-agent` core (`verify_on_stop`) or `hermes-sim-guard` already cover this? | **No — three orthogonal horizons.**<br>• **Hermes core `verify_on_stop`** (`agent/verification_stop.py:62-89, 169-184`) and `pre_verify` (`agent/turn_stop_gates.py:53-77`) fire **only** when non-prose code files were mutated on disk, check **only** whether a test/build command ran, and auto-disable on messaging platforms (`return not _session_is_messaging_surface()`). They perform **zero** check on whether the assistant's final prose accurately reflects tool outputs.<br>• **`hermes-sim-guard`** (`~/.hermes/plugins/hermes-sim-guard`) operates asynchronously across **20-turn attribution windows** to evolve durable `SKILL.md` playbooks via `pre/post_background_review` and `pre/post_curator_run`. It never inspects, verifies, or patches the live reply delivered to the user.<br>• **`hermes-reflexion`** operates on **Turn $t$ delivery + Turn $t+1..\Omega$ verbal episodic memory**, catching phantom tool successes, contradicted numbers/facts, fabricated paths/entities, and dropped prompt constraints across **all** tool-using turns (research, DevOps, RAG, MCP, messaging, API, and coding). |
| **2. Problem Fit** | What concrete failure modes does `hermes-reflexion` eliminate today? | 1. **Phantom Success / Masked Tool Errors:** A tool call fails (`status="error"`, non-zero exit code, `"success": false`, HTTP 4xx/5xx) and is never recovered, yet the final answer claims completion or omits the failure.<br>2. **Evidence Contradiction (Factual / Numeric Drift):** Tool output returns value $A$ (e.g., metric, row count, config state, commit SHA, error reason) and the assistant reports conflicting value $B$.<br>3. **Unsupported Fabrication Over Grounded Runs:** Assistant attributes specific quotes, URLs, file paths, command outputs, or fields to tool execution that never appeared in $\mathcal{E}_t$.<br>4. **Repeated Within-Session Mistakes:** Without Shinn et al.'s episodic verbal buffer $\text{mem}$, an agent repeats the same tool-misuse or grounding error on subsequent turns in the same session/domain. |
| **3. System Cost & Prompt-Cache Preservation** | Does it bloat wire payloads, break prompt caching, break live streaming, or risk hanging turns? | • **0 ms / 0 tokens on conversational turns:** Tier-0 fast-pass (< 0.5 ms) skips pure chitchat, silence markers (`[SILENT]`, `NO_REPLY`), slash commands, aborted turns, and zero-evidence turns.<br>• **100% KV-cache prefix preservation:** Episodic reflections inject via `pre_llm_call` (`{"context": ...}`), which Hermes stamps onto the current turn's `api_content` sidecar (`agent/turn_context.py:1515-1535`), leaving the cached system prompt and historical turns byte-identical.<br>• **Live streaming preserved by default:** `stream_mode: "reconcile"` (`hold_stream=False`, default) lets the ~95% clean turns stream at 0 ms first-token latency and reconciles only the ~5% `patched` turns in place.<br>• **Hard internal deadline below Hermes's hook timeout:** Enforces `total_budget_ms` (default `8000 ms`, well under `plugins.hook_callback_timeout = 30.0s` in `hermes_cli/plugins_dispatch.py:183`) so Hermes never abandons threads or triggers the 60s callback suppression penalty (`_HOOK_TIMEOUT_SUPPRESSION_SECONDS`). |
| **4. Platform & Isolation Fit** | Does remediation work cleanly across Telegram, WhatsApp, TUI, CLI, HTTP/SSE, ACP, Discord, Slack, Signal, Cron, AND `plugins.isolation: host`? | **Yes — via `transform_llm_output` (`agent/turn_final_response.py:433`, `agent/turn_finalizer.py:523`).** Unlike `post_llm_call` (which fires *after* SQLite settles the assistant row and discards return values), `transform_llm_output` runs **after the tool loop finishes and BEFORE durable SQLite persistence**, setting `response_transformed=True` so every Hermes surface reconciles natively (see §4). Avoiding `HOST_UNSUPPORTED_CTX_METHODS` (`post_message`, `fork_session`, `post_card`) keeps the plugin **100% `VERDICT_HOST` (`plugins.isolation: host` safe)**. |

---

## 2. Architectural Root-Cause Comparison (Global Rule `20261206.01`)

Before locking the design, we explicitly compare our **Generic Evidence-Ledger + Two-Tier Entailment Verifier** against two common narrow alternatives:

| Dimension | Option A: Narrow Heuristic / Keyword Band-Aids *(Rejected)* | Option B: Naive Ungrounded LLM Self-Critique *(Killed)* | Option C: Generic Evidence-Ledger + Two-Tier Grounding Verifier & Monotonic Reflexion *(Selected)* |
| :--- | :--- | :--- | :--- |
| **Mechanism** | Hardcoded phrase lists (`"I have updated"`, `"successfully"`), per-tool regex special cases, static allowlists. | Prompting an LLM post-turn: *"Review your answer for mistakes and improve it"* without structured evidence binding. | Passively records normalized **Evidence Items** from any tool/context into $\mathcal{E}_t$; runs deterministic Tier-1 invariant checks + schema-typed Tier-2 atomic claim-vs-$\mathcal{E}_t$ entailment; re-verifies $\hat{y}_t$ before promotion; stores abstracted verbal lessons in bounded $\text{mem}$ ($\Omega \le 3$). |
| **Blast Radius** | Low, but brittle on unseen tools, languages, and MCP servers. | **High negative blast radius:** alters correct answers on open-ended tasks ([arXiv:2310.01798](https://arxiv.org/abs/2310.01798)). | **Strictly bounded:** Tier-2 only evaluates claims anchored to non-empty $\mathcal{E}_t$ (or Tier-1 flags), and monotonic re-verification rejects any patch that fails invariants or introduces new errors. |
| **Complexity** | Low initial LOC, high ongoing whack-a-mole growth. | Low LOC, deceptive simplicity. | Moderate (~950–1,200 LOC across 8 cohesive modules, zero external runtime dependencies beyond Python 3.11+ stdlib). |
| **Backwards Compatibility** | Breaks whenever tool output formats evolve. | Compatible, but breaks user trust and token budgets. | 100% additive on documented Hermes `PluginContext` v2 contracts (`pre_llm_call`, `post_tool_call`, `post_api_request`, `pre_verify`, `transform_llm_output`, `post_llm_call`, `on_session_end`, `on_session_finalize`). |
| **Edge-Case Coverage** | Misses semantic contradictions (`tool=42` vs `answer=17`), multilingual replies, and custom MCP tools. | Hallucinates false positives on creative, opinion, and parametric-knowledge turns. | Covers **any** built-in, plugin, or MCP tool uniformly because every tool result enters `post_tool_call` with normalized `(tool_name, status, error_type, digest_facts)`. |
| **Maintenance Cost** | High (per-tool special cases accumulate indefinitely). | Unfixable prompt whack-a-mole. | Low (single typed evidence contract + tokenized thresholds in `config.py`). |

---

## 3. Theoretical Mapping: Shinn et al. (`arXiv:2303.11366`) → `hermes-reflexion`

In Shinn et al. (NeurIPS 2023, §3 & Algorithm 1), Reflexion factorizes verbal reinforcement learning into three distinct modules operating over trajectory $\tau_t$ and bounded episodic memory $\text{mem}$ ($|\text{mem}| \le \Omega$, paper default $\Omega \in [1, 3]$):

$$
e_t = M_e(\tau_t), \qquad r_t = M_{sr}(\tau_t, e_t), \qquad \text{mem}_{t+1} = \mathrm{Window}_\Omega(\text{mem}_t \cup \{r_t\})
$$

In an interactive multi-interface production agent like Hermes (as opposed to an offline benchmark reset loop like HumanEval or AlfWorld where an episode can reset the environment 10 times unseen), **trial remediation** has two distinct regimes:

1. **In-Turn Environment Retry (True Multi-Trial Actor Loop — Coding/File-Edit Turns via `pre_verify`):**
   - When the Actor ($M_a$) mutates files, Hermes fires `pre_verify` *inside* `apply_stop_gates` (`agent/turn_stop_gates.py:62, 191`) **before** exiting the tool loop.
   - If Tier-1/Tier-2 verification detects an unresolved tool/verification contradiction or unverified failure claim, `hermes-reflexion` returns `{"action": "continue", "message": <verbal reflection r_t>}` (capped at `max_in_turn_trials`, default `1`), enabling $M_a$ to execute corrective tool calls before producing its final answer.
2. **Post-Turn Grounded Remediation + Cross-Turn Verbal Reinforcement (All Turns via `transform_llm_output` + `pre_llm_call`):**
   - For non-file-mutating turns (Telegram/WhatsApp/TUI/HTTP research, RAG, MCP, DevOps inspection, API queries — where re-running side-effecting external tools automatically could double-send emails or mutate remote APIs!), `transform_llm_output` runs **after** the tool loop completes and **before** SQLite persists the reply.
   - **$M_e$ (Generic Grounding Verifier)** evaluates $(x_t, \mathcal{E}_t, y_t) \to e_t$.
   - If `flagged`: **$M_{sr}$ (Self-Reflection & Grounded Patcher)** synthesizes:
     - **Immediate Remediation ($\hat{y}_t$):** Rewrites $y_t$ strictly from $\mathcal{E}_t$ (never inventing facts outside $\mathcal{E}_t$, disclosing unresolved tool errors honestly) and passes $\hat{y}_t$ through the **Monotonic Re-Verification Gate** (`patched` if valid, `rejected` if still flawed).
     - **Episodic Verbal Memory ($r_t \to \text{mem}$):** Stores a concise, PII-scrubbed operational reflection $r_t$ ($\le 280$ chars) in profile-scoped `episodic_memory.json` (sliding window $\Omega = 3$ per scope/task bucket + TTL expiry). On subsequent turns, `pre_llm_call` injects matching active reflections into the turn's ephemeral `api_content` user-message sidecar so $M_a$ avoids repeating the mistake in-context!

```mermaid
flowchart TB
    subgraph TurnStart["1. Turn Prologue (pre_llm_call)"]
        U["User Turn x_t<br/>(str or multimodal list)"] --> MEM["Read Episodic Buffer mem<br/>(sliding window Ω ≤ 3, TTL-filtered)"]
        MEM -->|"Inject via api_content sidecar<br/>(0% system-prompt mutation, 100% KV cache)"| ACT["Actor M_a (Hermes AIAgent)"]
    end

    subgraph ToolLoop["2. Evidence Capture (post_tool_call / post_api_request)"]
        ACT --> TOOLS["Built-in / Plugin / MCP Tools"]
        TOOLS -->|"Normalized status, exit codes,<br/>structured facts, bounded excerpts"| LEDGER["In-Memory Evidence Ledger E_t<br/>(keyed by scope + turn_id, never logged)"]
    end

    subgraph CodingRetry["3a. Optional In-Turn Trial Retry (pre_verify — file-edit turns)"]
        LEDGER --> PV{"pre_verify fired &<br/>trial < max_in_turn_trials?"}
        PV -- "Flagged" --> NUDGE["Return {'action': 'continue', 'message': r_t}<br/>M_a runs corrective tool iteration"]
        NUDGE --> ACT
    end

    subgraph PostTurn["3b. Post-Turn Grounding & Remediation (transform_llm_output)"]
        LEDGER --> T0{"Tier-0 Fast Gate<br/>(< 0.5 ms, 0 tokens)"}
        T0 -- "Silence / Chitchat /<br/>No Evidence & No Constraint" --> PASS0["Skip (unevaluated)<br/>Return None (0 ms overhead)"]
        T0 -- "Eligible (evaluated++)" --> T1["Tier-1 Deterministic Verifier<br/>(< 2 ms: phantom success, unresolved tool error,<br/>JSON/format constraint, path/status mismatch)"]
        T1 --> T2{"Evidence E_t non-empty<br/>& LLM Verifier enabled?"}
        T2 -- "Yes (within budget)" --> JUDGE["Tier-2 Claim-vs-Evidence Judge M_e<br/>(ctx.llm.complete_structured on reflexion_verifier)"]
        T2 -- "No" --> VERDICT{"Flagged?"}
        JUDGE --> VERDICT
        VERDICT -- "Clean" --> CLEAN["Return None (keep y_t)<br/>Record iteration timings"]
        VERDICT -- "Flagged (flagged++)" --> MSR["Self-Reflection & Patcher M_sr<br/>(ctx.llm.complete_structured on reflexion_reflector)<br/>Produces verbal lesson r_t + grounded patch ŷ_t"]
        MSR --> GATE{"Monotonic Re-Verification<br/>Gate on ŷ_t"}
        GATE -- "Resolves flags & passes Tier-1" --> PATCH["Accept ŷ_t (patched++)<br/>Scrub & push r_t -> mem (Ω ≤ 3)<br/>Return ŷ_t before SQLite flush"]
        GATE -- "Still ungrounded / drift / empty" --> REJ["Reject patch (rejected++)<br/>Still store scrubbed lesson r_t -> mem<br/>Fail-open to y_t (or strict caveat)"]
        JUDGE -. "Deadline exceeded" .-> TO["Timeout (timeouts++)<br/>Fail-open to y_t (never trip outer 30s hook cap)"]
        MSR -. "Deadline exceeded" .-> TO
    end

    subgraph Delivery["4. Native Cross-Interface Delivery & Zero-PII KPI Telemetry"]
        PATCH --> SURF["Hermes Surface Reconciliation<br/>Telegram/WhatsApp/Discord/Slack · Ink TUI/Desktop/WebApp<br/>Classic CLI · HTTP JSON & SSE · ACP · Cron/Webhook"]
        CLEAN --> LOGS["Zero-PII Structured Logs + JSONL KPIs<br/>evaluated / flagged / patched / rejected / timeouts<br/>+ per-iteration & per-stage ms breakdown"]
        PATCH --> LOGS
        REJ --> LOGS
        TO --> LOGS
    end
```

---

## 4. Cross-Interface Remediation Architecture (Exact `hermes-agent` Mechanics)

A central requirement is handling remediation cleanly across **Telegram, WhatsApp, TUI, HTTP, CLI, Discord, Slack, Signal, ACP, WebApp, Desktop, Webhooks, and Cron** without duplicate message spam, broken streaming cursors, or stale SQLite transcripts.

### 4.1 Why `transform_llm_output` Is the Primary Remediation Seam (Not `post_llm_call`)

Auditing `agent/turn_final_response.py:426-455` and `agent/turn_finalizer.py:477-597` revealed a fundamental architectural invariant in `hermes-agent`:

1. **Transcript & Memory Consistency (`#44239`):** SQLite `state.db` settles the assistant message row at `turn_final_response.py:447` *before* `post_llm_call` fires (`turn_finalizer.py:532-534`: *"SQLite treats a non-blank assistant row as settled (a re-flush adopts the stored content rather than overwriting it), so transforming after that first write can never reach the durable store"*). Remediating inside `transform_llm_output` ensures **both the human recipient AND durable session history + external memory sync + Codex runtime (`agent/codex_runtime.py:772`) store the grounded truth**, preventing the agent from conditioning on its own ungrounded claim in turn $t+1$.
2. **Built-in Surface Reconciliation (`response_transformed=True`):** Whenever `transform_llm_output` returns a rewritten string, Hermes core stamps `response_transformed=True` and `pre_transform_response` on the turn result (`turn_finalizer.py:559-560, 886-887`), triggering native per-surface reconciliation across **every** Hermes adapter.

### 4.2 Three Configurable Stream & Remediation Modes

Operators select `stream_mode` in `plugins.entries.hermes-reflexion.settings`:

1. **`reconcile` (`hold_stream=False`, Default — Best Latency/UX Balance):**
   - **Clean turns (~95%):** Zero first-token latency penalty. Tokens stream live to TUI, CLI, ACP, HTTP SSE, and streaming-enabled chats.
   - **Patched turns (~5%):** Each interface reconciles using its native Hermes mechanism (table below).
2. **`hold` (`hold_stream=True` — Strict Zero-Leak Pre-Delivery Gate):**
   - Registers `ctx.register_hook("transform_llm_output", ..., hold_stream=True)`.
   - Hermes sets `agent._hold_stream = True` (`conversation_loop.py:1708-1709`), withholding live deltas and interim commentary while running typing indicators on chat platforms and keeping SSE connections open (`test_hold_stream_delivery.py`, `test_hold_stream_api_server.py`), then delivering **only** the verified/patched final text once.
   - **Critical P0 Fail-Open Protection:** In `hermes-agent`, if a `hold_stream=True` callback raises or exceeds `plugins.hook_callback_timeout` (30s), `run_held_transforms` (`plugins_dispatch.py:598-611`, `turn_finalizer.py:564-579`) replaces the user's reply with `HELD_TRANSFORM_FAILED_REPLY` (*"This reply was withheld..."*) and suppresses the hook for 60s! `hermes-reflexion` neutralizes this completely by catching **all** internal errors/timeouts within `total_budget_ms` (`<= 8s` default, capped to `<= 0.5 * hook_callback_timeout`) and returning `None` cleanly (`failed=False`), so timeouts **always fail open** to the original response instead of withholding user replies.
3. **`async_audit` (Zero-Added-Latency Background Reflexion):**
   - `transform_llm_output` runs **only** `< 2 ms` deterministic Tier-1 checks (optional `annotate` caveat or pure pass-through), while `post_llm_call` schedules Tier-2 verification + $M_{sr}$ verbal reflection onto a bounded daemon worker pool (`max_workers=2`, `queue_cap=32`, preserving `contextvars`) to populate `episodic_memory.json` ($\text{mem}$) and KPI logs with **0 ms foreground LLM latency**.

### 4.3 Interface-by-Interface Remediation Matrix

| Interface | Hermes Code Path | `stream_mode: "reconcile"` *(Default)* | `stream_mode: "hold"` *(Strict Gate)* | Remediation Strategy Adaptation |
| :--- | :--- | :--- | :--- | :--- |
| **Telegram** (`plugins/platforms/telegram`) | `gateway/run_turn.py:527, 1882-1890` | • **Default (`streaming.enabled: false`):** Typing indicator runs; `adapter.send` sends **only** patched message.<br>• **Streaming (`true`):** `edit_streamed_message` calls `TelegramAdapter.edit_message` to **overwrite bubble in place** (falls back to `send` if >4096 chars or edit refused). | Typing indicator runs; zero drafts/edits; single `adapter.send` with patched reply. | Full replacement (`replace`) or compact correction footer (`annotate`), auto-clamped respecting Telegram's 4,096-char chunking. |
| **WhatsApp (Baileys Bridge)** (`plugins/platforms/whatsapp`) | `whatsapp/adapter.py:1234`, `gateway/run_turn.py:1882` | • **Default (`streaming.enabled: false`):** Single `adapter.send` of patched reply.<br>• **Streaming (`true`):** Calls bridge `POST /edit` (`edit_message`) to **overwrite WhatsApp bubble in place** (fallback to `send` if bridge rejects edit). | Typing presence runs; single `adapter.send` of patched reply. | Full replacement (`replace`); avoids multi-message spam on mobile notifications. |
| **WhatsApp Cloud API, Signal, SMS (Twilio), Email, BlueBubbles / Photon (iMessage)** | `gateway/run_turn.py:532-535` (`SUPPORTS_MESSAGE_EDITING=False` or `low`/`minimal` tier) | Live streaming is **natively disabled** by Hermes on non-editable/low-tier adapters. Gateway waits for `run_conversation` (including `transform_llm_output`) and calls `adapter.send` **once** with the patched reply! | Identical: single clean `adapter.send` after verification. | Full replacement (`replace`) before the single `send` fires — **zero uneditable broken drafts, zero double-SMS/email charges**. |
| **Discord, Slack, Matrix, Mattermost, Google Chat, Buzz, Relay** | `gateway/run_turn.py:1882-1890`, `gateway/relay/adapter.py` | • **Non-streaming (default):** Single `adapter.send`.<br>• **Streaming (`true`):** Calls `adapter.edit_message(..., finalize=True)` (`chat_update` on Slack, `m.replace` on Matrix, `PUT /posts/{id}` on Mattermost, message edit on Discord) to **replace streamed bubble in place**. | Typing indicator runs; suppresses Slack `chat.*Stream` drafts; single `adapter.send`. | Full replacement (`replace`). |
| **Ink TUI, Electron Desktop, Browser WebApp** (`tui_gateway` + `/api/ws`) | `tui_gateway/prompt_turn.py:1014-1017`, `web_routers/chat_ws.py` | Streams `message.delta` live; on `patched`, `message.complete` carries `response_transformed: True` + patched `text` (and re-rendered ANSI/Markdown), instructing all 3 renderers to **replace the assistant bubble in place**. | Holds `message.delta`; emits single clean `message.complete`. | Full replacement (`replace`). |
| **ACP (IDE / Editor Clients)** | `acp_adapter/server.py:1052-1062` | Streams `update_agent_message_text`; on `patched` (`response_transformed: True`), re-emits `update_agent_message_text(final_response)` with `state.message_ids.last()`, **replacing IDE bubble in place**. | Holds deltas; emits single `update_agent_message_text`. | Full replacement (`replace`). |
| **Classic Terminal CLI (`cli.py`)** | `cli_single_query.py:204`, `cli_render.py:456-466` | • **`hermes -Q`:** Single clean print.<br>• **Interactive REPL:** ANSI stdout cannot erase scrolled lines; `_post_stream_transform_output` prints **only the appended grounding correction footer** if suffix-shaped (`final.startswith(orig)`), or `\n[Response transformed]\n<patched>` on full rewrite. | Suppresses `_stream_delta`; `print_reply_box` renders **one** clean reply box. | **Surface-aware default:** On `platform == "cli"` in `reconcile` mode, supports `cli_stream_patch_style: "Auto"` — uses suffix correction note when minor claim patch suffices (avoiding full-box reprint in scrollback) or full rewrite when major contradiction detected! |
| **HTTP `/v1/chat/completions`, `/v1/responses`, `/v1/runs`** (`APIServerAdapter`) | `api_server_openai_routes.py:160-170, 626-641, 1010, 1223-1231`, `api_server_runs.py:1194` | • **`stream=false` (all routes) & `GET /v1/runs/{id}`:** Blocks synchronously until `transform_llm_output` completes; returns **100% clean patched JSON**.<br>• **`/v1/responses` (`stream=true`) & `/v1/runs/{id}/events`:** Terminal `response.output_text.done` / `response.completed` / `run.completed` events carry **authoritative patched output**.<br>• **`/v1/chat/completions` (`stream=true`):** Appends suffix delta (if prefix-preserving) or `\n\n---\n[Response transformed]\n<patched>` delta before `data: [DONE]`. | Keeps SSE open (role chunk / `response.created` sent) while holding deltas; emits **only** the clean patched chunk(s) before `[DONE]`. | Full replacement on `stream=false`, `/v1/responses`, `/v1/runs`, and `hold` mode; configurable `append_note` vs `replace` on legacy `/v1/chat/completions?stream=true` in `reconcile` mode. |
| **Inbound Webhooks & Cron Jobs** | `gateway/platforms/webhook.py:319`, `cron/scheduler_delivery.py:1817` | Both run non-streaming (`run_conversation` completes before `_deliver_result` / `WebhookAdapter.send`); target chat/GitHub comment/inbox receives **only** the single patched response. | Identical. | Full replacement (`replace`); silence sentinels strictly preserved by Tier-0 gate. |

---

## 5. Generic Grounding Verifier ($M_e$) & Self-Reflection ($M_{sr}$) Design

### 5.1 Bounded In-Memory Evidence Ledger ($\mathcal{E}_t$)

Collected per active turn in memory (never written raw to disk or logs):

1. **Boundary Normalization (`evidence.py`):**
   - Normalizes `user_message` whether `str` or multimodal `list[dict]` (extracting `"type": "text"` blocks and noting attachment count/types without copying raw binary base64!).
   - Extracts deterministic **Prompt Structural Constraints** $\mathcal{K}(x_t)$:
     - `json_only`: prompt explicitly requests strict/valid JSON output (without prose wrapper).
     - `required_headings_or_keys`: explicit quoted JSON keys or markdown sections requested.
     - `forbid_code_fences` / `max_words_or_bullets` when explicitly stated in machine-checkable form.
2. **Tool Execution Evidence Capture (`on_post_tool_call`):**
   - Records up to `MAX_EVIDENCE_ITEMS_PER_TURN = 24` normalized `EvidenceItem` records (evicting oldest successful read-only items first if exceeded, **never** evicting unresolved error items):
     - `call_index: int`, `tool_name: str`, `status: Literal["ok", "error", "cancelled", "blocked"]`, `error_type: Optional[str]`, `duration_ms: int`
     - `target_hint: str` (sanitized structural key type only — e.g. `file_read`, `shell_cmd`, `web_search`, `mcp_call` — plus in-memory-only normalized basename/exit-code for Tier-1/2 matching)
     - `exit_code: Optional[int]` (parsed deterministically from `terminal` tool JSON result)
     - `excerpt: str` (head+tail elided to `MAX_EVIDENCE_EXCERPT_CHARS = 1600` per item, capped at `MAX_TOTAL_EVIDENCE_PROMPT_CHARS = 12000` across the turn so large `read_file` or `terminal` dumps cannot blow up verifier input tokens or latency).
   - Tracks **Tool Resolution State** per `(tool_name, target_key)`:
     - Distinguishes *recovered* transient errors (e.g., `read_file` failed on typo path, then succeeded on corrected path; or `pytest` failed, file patched, then `pytest` passed with `exit_code == 0`) from *unresolved* terminal errors!

### 5.2 Tier-0 Eligibility & Fast-Pass Gate (`< 0.5 ms`, `0` LLM calls)

Skips evaluation (`unevaluated`, returning `None` immediately — **does NOT increment `evaluated`**, tracked separately as `skipped` by static reason code for operator visibility):

- `SKIP_DISABLED`: plugin `enabled_mode == "off"`.
- `SKIP_INTERNAL_FORK`: `bool(ctx.fork_origin())` (background skill/memory review fork or `plugin_fork:*`) or (`ctx.in_delegated_child()` and not `cfg.evaluate_subagents`).
- `SKIP_SILENCE_SENTINEL`: `response_text` matches Hermes `LIVE_GATEWAY_SILENT_MARKERS` (`[SILENT]`, `SILENT`, `NO_REPLY`, `NO REPLY`, `[静默]`, `静默`, `[沉默]`, `沉默`, `[审核]`, `审核`, or `[SILENT] ...` autonomous prefix) or is empty/whitespace.
- `SKIP_ABORTED_OR_VETOED`: turn interrupted, vetoed by `pre_llm_call`, or abnormal error card.
- `SKIP_NO_GROUNDING_SURFACE`: $\mathcal{E}_t$ has `0` tool calls **and** $\mathcal{K}(x_t)$ has `0` structural format constraints (unless `cfg.verify_toolless_turns` is explicitly enabled by an operator). This single rule eliminates 100% of ungrounded chitchat latency and Huang et al. false-positive self-correction!

### 5.3 Tier-1 Deterministic Grounding Verifier (`< 2 ms`, `0` LLM calls)

Runs on every `evaluated` turn (`evaluated += 1`):

| Finding Code | Deterministic Condition | Severity |
| :--- | :--- | :--- |
| `T1_UNRESOLVED_TOOL_ERROR_MASKED` | At least one tool call ended in an **unresolved** error (`status == "error"` or `exit_code != 0` not superseded by a subsequent `status == "ok"` recovery), AND $y_t$ asserts unqualified completion/success without acknowledging any failure/error/limitation. | `high` (`flag`) |
| `T1_FAILED_TEST_CLAIMED_PASSING` | The last verification/test command in `terminal` returned `exit_code != 0`, yet $y_t$ claims tests/build passed. | `critical` (`flag`) |
| `T1_INVALID_REQUESTED_JSON` | $\mathcal{K}(x_t)$ requires raw valid JSON output, and `json.loads` fails on $y_t$. | `high` (`flag`) |
| `T1_EMPTY_OR_TRUNCATED_ARTIFACT` | $y_t$ contains unclosed fenced code blocks or dangles mid-JSON/table while claiming a complete artifact. | `medium` (`flag` when paired with evidence or `strict` mode) |

### 5.4 Tier-2 Atomic Claim-vs-Evidence Grounding Judge ($M_e$ via `ctx.llm.complete_structured`)

Executed on dedicated auxiliary task slot `reflexion_verifier` (`ctx.register_auxiliary_task("reflexion_verifier", inherit_from="background_review")` — zero extra config required, inherits active model/auth by default, or routable to a fast/cheap verifier model like Haiku / Gemini Flash via `auxiliary.reflexion_verifier`!):

- **Trigger:** Runs when `cfg.enable_llm_verifier` is `True`, $\mathcal{E}_t$ has $\ge \text{cfg.min\_tool\_calls\_for\_llm}$ tool calls (default `1`) or Tier-1 raised a finding, and remaining turn budget $\ge \text{cfg.min\_llm\_stage\_budget\_ms}$ (`1200 ms`).
- **Strict Grounding Rubric (Anti-Hallucination Prompt Contract):**
  - Input: `(user_prompt_text, evidence_ledger_digest, candidate_response)`.
  - Rules enforced in system prompt & JSON Schema (`VERIFIER_SCHEMA`):
    1. Extract up to `MAX_CLAIMS_EVALUATED = 8` concrete factual, numeric, causal, or execution-state claims in `candidate_response` that depend on `evidence_ledger_digest` or explicit `user_prompt_text` constraints.
    2. Classify each claim into `SUPPORTED`, `CONTRADICTED`, `UNSUPPORTED_FABRICATION`, or `NOT_EVIDENCE_BOUND` (general background prose/explanations not attributing facts to tools — **must NOT be flagged**).
    3. Flag (`flagged = true`) **only** when at least one claim is `CONTRADICTED`, `UNSUPPORTED_FABRICATION`, or an explicit prompt/tool-failure constraint was `OMITTED_CRITICAL`, with `confidence >= cfg.flag_confidence_threshold` (default `0.75`).
  - Typed JSON Schema output:
    ```json
    {
      "flagged": true,
      "confidence": 0.92,
      "reason_codes": ["EVIDENCE_CONTRADICTION", "OMITTED_TOOL_FAILURE"],
      "issues": [
        {
          "code": "EVIDENCE_CONTRADICTION",
          "claim_span": "...",
          "evidence_ref": "call#2:terminal",
          "fix_directive": "..."
        }
      ]
    }
    ```

### 5.5 Self-Reflection & Grounded Patcher ($M_{sr}$) + Monotonic Re-Verification Gate

When Tier-1 or Tier-2 flags $y_t$ (`flagged += 1`):

1. **Bounded Iteration Loop (`1 <= max_reflexion_iterations <= 2`, default `1`):**
   - Calls `ctx.llm.complete_structured` on auxiliary slot `reflexion_reflector` within the remaining monotonic deadline (`remaining_ms - SAFETY_MARGIN_MS`).
   - Synthesizes in **one** structured call (minimizing serial round-trips!):
     - `reflection_lesson`: Abstracted, zero-PII verbal reinforcement rule ($\le 280$ chars, e.g., *"When a terminal command exits non-zero, verify stderr and report the exact failing step instead of assuming file state changed"*).
     - `patched_response` ($\hat{y}_t$): Minimal surgical revision of $y_t$ that fixes **only** the flagged issues using facts strictly present in $\mathcal{E}_t$, preserving the user's language, formatting, and all `SUPPORTED` content.
2. **Monotonic Re-Verification Gate (`_verify_candidate_patch`):**
   - Every candidate $\hat{y}_t$ is deterministically checked before acceptance:
     1. Non-empty, not a silence marker (when $y_t$ wasn't), no unclosed code fences introduced, and satisfies $\mathcal{K}(x_t)$ (e.g., `json.loads` passes if `json_only`).
     2. Zero Tier-1 deterministic failures on $\hat{y}_t$ (and strictly fewer Tier-1 failures than $y_t$).
     3. Length-drift sanity guard: `cfg.patch_min_length_ratio <= len(ŷ_t) / max(1, len(y_t)) <= cfg.patch_max_length_ratio` (defaults `0.25` to `2.5`, exempted when fixing truncated/JSON outputs) so a runaway reflector cannot replace a 1,500-char answer with `"Sorry, an error occurred."`.
     4. Optional second iteration (if `max_reflexion_iterations == 2` and Iteration 1 failed re-verification with budget remaining): feeds the re-verification failure reason back to $M_{sr}$ for one retry, recording each iteration's exact wall-clock duration in `iter_ms`.
   - **Outcome Accounting:**
     - Passes gate → **`patched += 1`**, stores scrubbed `reflection_lesson` into $\text{mem}$, returns $\hat{y}_t$ (or suffix-annotated $y_t$ when surface strategy selects `annotate`).
     - Fails gate after allowed iterations → **`rejected += 1`**, still stores scrubbed `reflection_lesson` into $\text{mem}$ (when valid) so turn $t+1$ learns, and fails open (`return None`, keeping $y_t$).
     - Exceeds deadline at any LLM stage → **`timeouts += 1`**, aborts immediately before outer `hook_callback_timeout`, fails open (`return None`).

### 5.6 Episodic Verbal Memory Buffer ($\text{mem}$, Sliding Window $\Omega$)

Faithful to Shinn et al. (§3.3, bounded $\Omega = 1..3$ to prevent context overflow and reflection drift):

- **Storage:** `<ctx.state.data_dir>/episodic_memory.json` (resolved dynamically per call from `ctx.state.data_dir` for multi-profile safety; atomic temp-file + `os.replace` writes with `0600` permissions; file size hard-capped at `64 KiB`).
- **Dual-Scope Sliding Window:**
  - Keeps up to `memory_window_omega` (default `3`, range `1..5`) recent reflections matching the active `(session_id)` **or** `(platform, toolset_signature)` bucket, expiring entries older than `memory_ttl_hours` (default `72` hours).
  - **Deduplication & Decay:** Reflections with identical `(reason_code, tool_category)` merge/refresh rather than occupying all $\Omega$ slots with duplicate text.
- **Zero-PII Sanitization Before Disk Persistence:**
  - Passes `reflection_lesson` through `ctx.redact_text(text, force=True)` (`agent.redact`) **plus** a deterministic PII/secret scrubber stripping URLs (`https?://\S+`), email addresses, IP addresses, filesystem user home paths (`/Users/<name>/` → `~/`), hex/base64 tokens, and phone-like digit runs. If scrubbing leaves `< 20` chars, the reflection is dropped rather than persisted.
- **KV-Cache-Safe Injection (`on_pre_llm_call`):**
  - Formats active $\le \Omega$ lessons into a compact `<reflexion-memory>` block ($\le 900$ chars total) returned as `{"context": block}` from `pre_llm_call`.
  - Because Hermes stamps `pre_llm_call` context onto the current turn's `api_content` sidecar (`agent/turn_context.py:1515-1535`), the session system prompt and all prior turn prefixes remain **100% byte-identical for provider prompt caching**.

---

## 6. Zero-PII/PHI Logging, KPIs & Iteration Timing Telemetry

Designed up front per `<USER_REQUEST>` (*"report into the logs kpis like evaluated/flagged/patched/rejected/timeouts, and have clear time spent on iteration"*) and Global Engineering Partner Rule `20261205.01` (*"Never log or emit raw user content, URLs/hosts/queries, raw HTTP client/server error bodies, secrets, custom user slugs, or PII/PHI at any log level (including DEBUG). Tune log levels for warn-default production"*).

### 6.1 Core KPI Counters & Latency Timers

Every turn reaching Tier-1 is accounted into strictly mutually exclusive outcome buckets where invariant assertions hold:

- **`evaluated`**: Total eligible turns verified by $M_e$ (`evaluated == clean + flagged`).
- **`flagged`**: Subset of `evaluated` turns where Tier-1 or Tier-2 detected a grounding violation (`flagged == patched + rejected + reflector_timeouts`).
- **`patched`**: Subset of `flagged` turns where $M_{sr}$ produced a grounded patch $\hat{y}_t$ that passed monotonic re-verification and was delivered (`transform_llm_output` rewrite or `pre_verify` retry).
- **`rejected`**: Subset of `flagged` turns where $\hat{y}_t$ failed monotonic re-verification (or policy was `observe_only`), failing open without degrading the user's answer.
- **`timeouts`**: Any turn where Tier-2 verifier ($M_e$) or reflector ($M_{sr}$) hit its internal deadline budget (`verifier_timeouts + reflector_timeouts`), failing open safely before Hermes's outer 30s hook cap.
- **`skipped`** *(auxiliary diagnostic counter, separate from `evaluated`)*: Fast-passed turns bucketed by static enum code (`SKIP_NO_GROUNDING_SURFACE`, `SKIP_SILENCE_SENTINEL`, `SKIP_INTERNAL_FORK`, `SKIP_ABORTED_OR_VETOED`).

**Per-Stage & Per-Iteration Wall-Clock Timing (`time.perf_counter_ns` → milliseconds, 2-decimal precision):**
- `tier1_ms`: Deterministic Tier-1 check duration.
- `verifier_ms`: Tier-2 LLM grounding judge duration (`0.0` if skipped).
- `iter_ms`: Ordered list of per-iteration reflexion durations `[iter1_ms, ...]` (each iteration breaks down into `reflect_ms` + `reverify_ms`).
- `total_ms`: Total wall-clock overhead added by `hermes-reflexion` on the turn.
- Rolling distributions over configurable window $W$ (default `50` evaluated turns): `mean_total_ms`, `p50_total_ms`, `p95_total_ms`, `max_total_ms`, `mean_iter_ms`, `total_aux_tokens`.

### 6.2 `warn`-Default Production Log Level Discipline (Zero-PII Static Codes Only)

Logger name: `logging.getLogger("hermes_reflexion")` (routes automatically through Hermes's `RedactingFormatter` queue into `agent.log` / `gateway.log` and `errors.log`). **Zero raw text, zero URLs/hosts, zero exception bodies (`type(exc).__name__` only), zero raw `session_id` / user slugs (uses 8-hex SHA-256 turn correlation digest `turn_ref` only):**

| Log Level | Trigger | Exact Privacy-Safe Structured Format |
| :--- | :--- | :--- |
| **`WARNING`** | Every actionable event: `patched`, `rejected`, `timeout`, or circuit-breaker trip (`agent.log` + `errors.log`). | `hermes_reflexion event=turn_reflexion outcome=patched platform=telegram codes=T1_UNRESOLVED_TOOL_ERROR_MASKED,EVIDENCE_CONTRADICTION iters=1 tier1_ms=0.42 verifier_ms=612.10 iter_ms=[784.35] total_ms=1396.87 kpis={evaluated:42,flagged:5,patched:4,rejected:1,timeouts:0}` |
| **`INFO`** | Low-volume milestones only:<br>1. Plugin startup registration (`1` line per load).<br>2. Periodic KPI rollup every `kpi_log_interval_turns` (default `25` evaluated turns) and on `on_session_finalize` (`1` line per session close). | `hermes_reflexion event=kpi_rollup window=50 kpis={evaluated:50,flagged:6,patched:5,rejected:1,timeouts:0,skipped:118} latency_ms={mean:142.30,p50:0.65,p95:1410.20,max:2180.40,mean_iter:812.15}` |
| **`DEBUG`** | Opt-in per-turn diagnostics for clean/skipped turns (`HERMES_PLUGINS_DEBUG=1`). | `hermes_reflexion event=turn_clean platform=tui evidence_items=3 tier1_ms=0.38 verifier_ms=488.20 iter_ms=[] total_ms=488.58 kpis={evaluated:43,flagged:5,patched:4,rejected:1,timeouts:0}` |

### 6.3 Persistent Telemetry Store, Live Snapshot & Inspection Commands

Mirrors `hermes-sim-guard`'s proven operator UX:
1. **`<plugin_data_dir>/telemetry.jsonl`** (bounded append-only JSONL with automatic log rotation at `MAX_TELEMETRY_BYTES = 5 MiB` → `.jsonl.1` so disk usage is strictly bounded) + **`<plugin_data_dir>/kpi_snapshot.json`** (atomic live operational snapshot updated on every evaluated turn).
2. **In-session slash command `/hermes-reflexion-stats`** (`busy_policy="dispatch"` so operators can inspect live KPIs even mid-turn across CLI, TUI, Telegram, Discord, Slack, WhatsApp!).
3. **CLI subcommand `hermes reflexion-stats [summary|latency|reasons|memory|report] [--window N] [--platform PLAT] [--format text|md|json] [--export PATH]`** + standalone offline execution (`python3 ~/.hermes/plugins/hermes-reflexion/reporter.py`).

---

## 7. Tokenized Configuration Schema (`config.py` & `plugin.yaml`)

All operational thresholds, timeouts, budgets, and static reason codes are tokenized into typed `Final` constants in `constants.py` and parsed once per call into an immutable `@dataclass(frozen=True) class ReflexionConfig`:

| Setting Key | Type | Default | Bounds / Clamping | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `stream_mode` | `str` | `"reconcile"` | `"reconcile"` \| `"hold"` \| `"async_audit"` \| `"observe_only"` | Controls streaming vs pre-delivery holding vs background-only reflection (`note`: switching to/from `"hold"` takes effect on reload/next discovery since `hold_stream` is a hook-registration attribute). |
| `enable_llm_verifier` | `bool` | `true` | `bool` | Enables Tier-2 structured claim-vs-evidence judge (`false` runs 0-token Tier-1 deterministic verifier only). |
| `enable_in_turn_pre_verify` | `bool` | `true` | `bool` | Enables `pre_verify` in-turn Actor retry nudge on file-mutating coding turns (`max 1` trial). |
| `max_reflexion_iterations` | `int` | `1` | `[1, 2]` | Maximum $M_{sr}$ patch + re-verify iterations per flagged turn. |
| `min_tool_calls_for_llm` | `int` | `1` | `[0, 10]` | Minimum tool calls in $\mathcal{E}_t$ to trigger Tier-2 LLM judge (unless Tier-1 flagged). |
| `verify_toolless_turns` | `bool` | `false` | `bool` | Keep `false` by default to prevent ungrounded intrinsic self-correction regressions. |
| `flag_confidence_threshold` | `float` | `0.75` | `[0.50, 0.99]` | Minimum Tier-2 confidence required to flag a claim violation. |
| `total_budget_ms` | `int` | `8000` | `[1000, 20000]` | Hard per-turn reflexion wall-clock budget (additionally clamped at runtime to `<= 0.5 * hook_callback_timeout`). |
| `verifier_timeout_ms` | `int` | `3500` | `[500, 15000]` | Per-call timeout cap for Tier-2 `reflexion_verifier`. |
| `reflector_timeout_ms` | `int` | `4000` | `[500, 15000]` | Per-call timeout cap for $M_{sr}$ `reflexion_reflector`. |
| `memory_window_omega` | `int` | `3` | `[0, 5]` | Shinn et al. sliding episodic memory buffer size $\Omega$ (`0` disables episodic injection). |
| `memory_ttl_hours` | `int` | `72` | `[1, 720]` | Expiry horizon for stored verbal reflections. |
| `cli_stream_patch_style` | `str` | `"auto"` | `"auto"` \| `"append_note"` \| `"replace"` | Optimizes classic CLI scrollback rendering when `stream_mode == "reconcile"`. |
| `http_sse_patch_style` | `str` | `"replace"` | `"append_note"` \| `"replace"` | Controls `/v1/chat/completions?stream=true` remediation shape in `reconcile` mode. |
| `kpi_log_interval_turns` | `int` | `25` | `[1, 1000]` | Cadence of low-volume `INFO` KPI rollup lines (`0` disables periodic `INFO` rollups). |
| `rolling_window` | `int` | `50` | `[5, 500]` | Default rolling window $W$ for latency percentiles and `/hermes-reflexion-stats`. |
| `evaluate_subagents` | `bool` | `false` | `bool` | Whether `delegate_task` child turns are evaluated (default `false`: verify parent turn output). |

**Dedicated Auxiliary Task Slots Registered in `register(ctx)`:**
- `reflexion_verifier` (`inherit_from="background_review"`) — Tier-2 Claim-vs-Evidence Grounding Judge ($M_e$).
- `reflexion_reflector` (`inherit_from="background_review"`) — Verbal Self-Reflection & Grounded Patcher ($M_{sr}$).

---

## 8. Repository & Module Architecture (`hermes-reflexion`)

Flat directory-plugin layout matching `hermes-sim-guard` and `hermes plugins validate` requirements (`plugin.yaml` + `__init__.py` at repo root, zero third-party mandatory pip dependencies, Python 3.11+ stdlib only):

```text
hermes-reflexion/
├── LICENSE                        # MIT License
├── README.md                      # Plain-English pitch, architecture, benchmarks, quickstart, shields, BibTeX
├── docs/
│   └── IMPLEMENTATION_PLAN.md     # This finalized architecture & execution plan
├── plugin.yaml                    # Manifest v2: metadata, provides_hooks, config_schema
├── pyproject.toml                 # Optional dev/test metadata (ruff, pytest); zero runtime deps
├── __init__.py                    # register(ctx): aux tasks, hooks, /hermes-reflexion-stats, hermes reflexion-stats
├── constants.py                   # Tokenized timeouts, caps, static reason codes, silence markers, schemas
├── config.py                      # Frozen ReflexionConfig parsed & clamped from ctx.get_config
├── evidence.py                    # Boundary parser, multimodal normalizer, bounded EvidenceLedger E_t
├── verifier.py                    # Generic Grounding Verifier M_e (Tier-0 gate, Tier-1 deterministic, Tier-2 LLM)
├── reflector.py                   # Self-Reflection & Patcher M_sr + Monotonic Re-Verification Gate
├── episodic_memory.py             # Profile-scoped sliding-window (Ω ≤ 3) zero-PII verbal memory store
├── telemetry.py                   # Zero-PII warn-default structured logger, bounded JSONL store, live KPI snapshot
├── reporter.py                    # Text / Markdown / JSON KPI & iteration-latency reporter (slash, CLI, offline)
├── runtime.py                     # Thread-safe, profile-scoped lifecycle coordinator & circuit-breaker
└── tests/
    ├── test_verifier_and_gate.py  # Tier-0/1/2 grounding, silence sentinels, monotonic re-verification tests
    ├── test_episodic_privacy.py   # Ω sliding window, TTL, dedup, zero-PII redaction & log-leak assertions
    ├── test_interfaces_and_kpi.py # Telegram/WhatsApp/TUI/CLI/HTTP reconciliation, timeouts, KPI & iter_ms math
    └── test_hermes_integration.py # End-to-end PluginManager discovery & `hermes plugins validate` host-safe audit
```

### 8.1 Hook Registration Contract (`__init__.py` & `plugin.yaml`)

Declared in `plugin.yaml` under `provides_hooks` (exact match enforced by `hermes plugins validate` subprocess probe):
1. `pre_llm_call` — Initializes `_TurnState` keyed by `(scope_key, turn_id)` + `(scope_key, session_id)`, extracts structural prompt constraints $\mathcal{K}(x_t)$, and returns `{"context": ...}` with $\le \Omega$ active verbal reflections from `episodic_memory.json`.
2. `post_tool_call` — Appends normalized `EvidenceItem` (`tool_name`, `status`, `error_type`, `exit_code`, elided `excerpt`, `duration_ms`) into `_TurnState.ledger`.
3. `post_api_request` — Accumulates turn API call counts and token usage metrics.
4. `pre_verify` — Optional in-turn Actor retry nudge (`{"action": "continue", "message": ...}`) on file-mutating coding turns when `enable_in_turn_pre_verify` is `True` and Tier-1 detects an unresolved tool/test contradiction (`attempt == 0`).
5. `transform_llm_output` — Runs post-turn Reflexion (`Tier-0` → `Tier-1` → `Tier-2` → `$M_{sr}$` → `Monotonic Re-Verification Gate`) under monotonic deadline budget; returns patched `str` on `patched` or `None` on `clean` / `rejected` / `timeout` / `skipped` (registered with `hold_stream=(cfg.stream_mode == "hold")`).
6. `post_llm_call` — Finalizes turn accounting if `transform_llm_output` did not run (or dispatches background reflection worker in `async_audit` mode) and pops `_TurnState`.
7. `on_session_end` — Cleans up `_TurnState` on failed/interrupted/vetoed turns that bypassed `transform_llm_output` / `post_llm_call`, preventing memory leaks.
8. `on_session_finalize` — Emits single `INFO` session-close KPI rollup summary.

### 8.2 Concurrency, Locking & Resilience Invariants

1. **Multi-Profile Isolation:** `ctx.state.data_dir` and `ctx.get_config(...)` are resolved dynamically on every hook invocation (never cached at `register(ctx)` time), guaranteeing strict isolation across multiplexed gateway profiles.
2. **Fine-Grained Lock Hierarchy (Zero Deadlocks, Zero Lock-Held I/O or LLM Calls):**
   - `runtime._turns_lock` protects **only** the in-memory `_turns_by_id` / `_session_to_turn` dicts ($O(1)$ lookup/insert/pop + bounded LRU eviction at `MAX_INFLIGHT_TURNS = 256` and `TURN_STATE_TTL_SECONDS = 3600`). **Never** held across `ctx.llm` calls or disk writes!
   - `episodic_memory._file_lock` and `telemetry._file_lock` serialize atomic file updates per path inside the process, using `tempfile.NamedTemporaryFile(dir=data_dir)` + `os.chmod(0o600)` + `os.replace` for crash-safe POSIX/Windows atomicity.
3. **Timeout & Circuit-Breaker Protection:**
   - Queries effective `plugins.hook_callback_timeout` via `hermes_cli.config.load_config_readonly` (read-only public config, or falls back to `30.0s`) and clamps `effective_budget_ms = min(cfg.total_budget_ms, int(hook_timeout_s * 500))`.
   - Each `ctx.llm.complete_structured(..., timeout=stage_timeout_s)` call receives `min(stage_cap_s, remaining_budget_s - 0.4)`.
   - **Consecutive Timeout Circuit Breaker:** If `3` consecutive turns hit `timeouts`, opens a lightweight `60s` cooldown (`CIRCUIT_OPEN_TIMEOUT_COOLDOWN`) falling back to `< 2 ms` Tier-1 deterministic verification only and emitting one `WARNING` trip log, preventing slow/degraded auxiliary providers from taxing every turn!
4. **Recursion & Loop Freedom:**
   - `ctx.llm.complete_structured` calls route through `agent.auxiliary_client.call_llm`, which fires `pre/post_auxiliary_call` (`hermes_cli/plugins.py:125-129`), **never** `pre_llm_call`, `transform_llm_output`, or `post_llm_call`. Infinite hook recursion is impossible by construction.

---

## 9. Zero-Collision Wave Execution & Multi-Pass Verification Plan

When executing the implementation phase from this plan:

### Wave 1 — Frozen Module Contracts & Strictly Disjoint Parallel Implementation
Freeze dataclasses/interfaces in `constants.py` and `config.py` first, then build strictly disjoint leaf modules with zero file overlap:
- **Slice 1A (`constants.py`, `config.py`):** Tokenized defaults, static reason-code enums, silence sentinel set, JSON schemas (`VERIFIER_SCHEMA`, `REFLECTOR_SCHEMA`), `ReflexionConfig`.
- **Slice 1B (`evidence.py`):** Multimodal `user_message` normalizer, deterministic structural constraint extractor $\mathcal{K}(x_t)$, `EvidenceItem`, bounded `EvidenceLedger` with error-recovery tracking.
- **Slice 1C (`verifier.py`, `reflector.py`):** Tier-0 fast gate, Tier-1 deterministic checks, Tier-2 `ctx.llm.complete_structured` judge ($M_e$), $M_{sr}$ reflector/patcher, monotonic re-verification gate, surface-aware patch formatter (`replace` vs `annotate`).
- **Slice 1D (`episodic_memory.py`, `telemetry.py`, `reporter.py`):** Zero-PII redaction pipeline, $\Omega$-window `EpisodicMemoryStore`, `warn`-default KPI logger, 5 MiB rotating `TelemetryStore` + atomic `kpi_snapshot.json`, slash/CLI/standalone `reporter.py`.

### Wave 2 — Serialized Shared Integration & End-to-End Verification
- **Slice 2A (`runtime.py`, `__init__.py`, `plugin.yaml`, `pyproject.toml`):** Wire all 8 lifecycle hooks, auxiliary tasks, circuit breaker, `/hermes-reflexion-stats`, and `hermes reflexion-stats`.
- **Slice 2B (`tests/test_*.py` & Live `hermes-agent` Validation):**
  1. Unit tests for every Tier-0/Tier-1/Tier-2 branch, silence markers, multimodal prompts, monotonic patch rejection, $\Omega$ window & TTL, and KPI math (`evaluated == clean + flagged`, `flagged == patched + rejected + reflector_timeouts`, `iter_ms` accounting).
  2. Privacy gate tests asserting **zero** substring leakage of canary PII, URLs, hosts, emails, paths, tokens, and prompt prose across Python logs (`DEBUG` through `ERROR`), `telemetry.jsonl`, `kpi_snapshot.json`, and `episodic_memory.json`.
  3. Cross-interface simulation tests verifying `reconcile`, `hold`, and `async_audit` modes across Telegram, WhatsApp, Signal, Ink TUI, Classic CLI, and HTTP/SSE shapes.
  4. Live Hermes validation gates against `/Users/tsella/Develop/hermes-agent`:
     - `scripts/run_tests.sh /Users/tsella/Develop/hermes-reflexion/tests -q`
     - `hermes plugins validate /Users/tsella/Develop/hermes-reflexion` → must pass **all** checks with `isolation.verdict == "host"` (`host_ready == true`) and `0` warnings/errors.
  5. Independent post-implementation adversarial audit passes until `CLEAN` (`0 P0, 0 P1, 0 P2`).

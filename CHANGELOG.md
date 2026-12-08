# Changelog

All notable changes to `hermes-reflexion` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.1.2] - 2026-12-08

### Fixed
- **Zero-Config Reasoning-Model Reliability & `<think>`-Aware Structured Output Recovery (`runtime.py`, `verifier.py`, `reflector.py`, `constants.py`)**:
  - Resolved zero-config `verifier_timeout` and `verifier_error` failures when `ctx.llm.complete_structured` routes through frontier/reasoning main models (`o3`, Claude extended thinking, Gemini 2.5 Pro, DeepSeek-R1, Qwen3) with no `auxiliary.reflexion_*` model overrides configured.
  - Rebalanced default wall-clock budgets to `total_budget_ms = 12000` (was `8000`, remaining strictly below `0.5 * 30000 = 15000 ms` default `hook_callback_timeout`), `verifier_timeout_ms = 6000` (was `3500`), and `reflector_timeout_ms = 6500` (was `4000`, preventing Stage-2 starvation after a `4.5–5.5s` verifier pass).
  - Tokenized reasoning-model-safe `max_tokens` limits (`VERIFIER_MAX_TOKENS = 2048`, `REFLECT_ONLY_MAX_TOKENS = 1024`, `CLI_APPEND_NOTE_MAX_TOKENS = 1024`, `REFLECT_PATCH_MIN_MAX_TOKENS = 2048`, `REFLECT_PATCH_MAX_MAX_TOKENS = 4096`, and `(target_chars // 2) + 1280` patch headroom) so chain-of-thought tokens no longer exhaust `max_tokens` before JSON emission.
  - Added `_recover_or_classify_structured_output` and `_normalize_structured_payload` in `runtime.py` to recover valid structured JSON from `<think>...</think>` / `<thinking>...</thinking>` reasoning traces, reverse-ordered markdown code fences, balanced `JSONDecoder.raw_decode` brace scanning, and top-level `jsonschema.ValidationError.instance` prompt-compliance envelopes while rejecting unclosed `<think>` scratchpads and malformed nested field types.
- **Cross-Provider Portable, Violations-Only JSON Schemas (`constants.py`, `verifier.py`, `reflector.py`)**:
  - Replaced `VERIFIER_SCHEMA` with a compact, violations-only schema (`required: ["flagged", "issues"]`, omitting `"claims"` so clean turns emit only `{"flagged": false, "issues": []}` in ~12 output tokens) while keeping `_parse_tier2_issues` 100% backwards-compatible with legacy/prompt-compliance shapes (`claims`, `violations`, `findings`, `CONTRADICTED`, `null` fields, string floats).
  - Enforced `"additionalProperties": false` on every `"type": "object"` node and eliminated `"minimum"`/`"maximum"` numeric keywords and `["string", "null"]` union type arrays across `VERIFIER_SCHEMA`, `REFLECTOR_PATCH_SCHEMA`, and `REFLECTOR_ONLY_SCHEMA` for strict HTTP-400-free compatibility across OpenAI `json_schema`, Anthropic `output_config.format.json_schema`, Gemini `response_schema`, OpenRouter, and `jsonschema.validate`.

### Added
- **Closed Zero-PII Diagnostic Error & Timeout Sub-Codes (`constants.py`, `runtime.py`, `verifier.py`, `reflector.py`)**:
  - Added `error_code: str | None = None` to `BoundedLlmResponse` and 11 closed static diagnostic reason codes (`ERR_LLM_EMPTY_OUTPUT`, `ERR_LLM_THINK_TRUNCATED`, `ERR_LLM_JSON_TRUNCATED`, `ERR_LLM_JSON_INVALID`, `ERR_LLM_NON_OBJECT_JSON`, `ERR_LLM_SCHEMA_INVALID`, `ERR_LLM_UNAVAILABLE`, `ERR_LLM_PROVIDER_ERROR`, `ERR_LLM_DEADLINE_TIMEOUT`, `ERR_LLM_BUDGET_EXHAUSTED`, `ERR_LLM_CIRCUIT_OPEN`) propagated into `VerificationVerdict.reason_codes`, `ReflexionPatchOutcome.reason_codes`, `telemetry.jsonl`, `kpi_snapshot.json` (`by_reason_code`), `WARNING` logs, and `/hermes-reflexion-stats reasons` with zero raw LLM text or exception message leakage.

## [0.1.1] - 2026-12-07

### Fixed
- **Cross-Version `PluginContext` & `RemotePluginContext` Signature Compatibility (`__init__.py`, `runtime.py`)**:
  - Resolved a load-time `TypeError` (`unexpected keyword argument 'busy_policy'`) on Hermes installations built prior to commit `f476899bbd` (`2026-11-28`), where `busy_policy` existed on built-in `CommandDef` entries (`2006cd5895`, `2026-07-29`) before being exposed on `PluginContext.register_command`.
  - Added two-phase optional keyword negotiation (`call_with_supported_kwargs`): static `inspect.signature` filtering (`VAR_KEYWORD`-aware) for in-process `PluginContext` methods, paired with iterative `TypeError` / `PluginHostError` (`RuntimeError`) retry stripping rejected optional keyword arguments across subprocess-isolated `RemotePluginContext` (`functools.partial`) proxies without masking internal errors.
  - Guarded optional `PluginContext` capabilities and evolutionary parameters across `ctx.register_command` (`busy_policy`, `argument_mode`), `ctx.register_hook` (`hold_stream`, recording `registered_hold_stream` truthfully only when accepted by the host), `ctx.register_auxiliary_task` (`inherit_from`), `ctx.register_cli_command` (`description`), `ctx.on_unload`, and `ctx.llm.complete_structured` (`purpose`, `task`).

## [0.1.0] - 2026-12-07

Initial production release of `hermes-reflexion`, implementing an evidence-grounded post-turn **Reflexion** loop ([arXiv:2303.11366v4](https://arxiv.org/abs/2303.11366), Shinn et al., NeurIPS 2023) for [`NousResearch/hermes-agent`](https://github.com/NousResearch/hermes-agent), explicitly guarded against ungrounded intrinsic self-correction regressions per Huang et al. ([arXiv:2310.01798](https://arxiv.org/abs/2310.01798), ICLR 2024).

### Added
- **Evidence-Grounded Reflexion Loop (`runtime.py`, `evidence.py`, `__init__.py`)**:
  - Passive in-memory `EvidenceLedger` ($\mathcal{E}_t$) capturing up to `24` normalized, secret-redacted `EvidenceItem` records per turn (tool call status, error type, parsed exit code, duration, and head+tail elided `1,600`-char excerpt up to `12,000` total prompt chars) while preserving unresolved errors during capacity eviction.
  - Multimodal `user_message` normalization (`str` and OpenAI/Hermes content-part lists, counting non-text media attachments without copying base64 payloads) and deterministic structural prompt-constraint extraction (`json_only`).
  - Two dedicated Hermes auxiliary LLM task slots (`reflexion_verifier` for $M_e$ and `reflexion_reflector` for $M_{sr}$) with structured JSON schema outputs.
- **Two-Tier Generic Grounding Verifier (`verifier.py`)**:
  - **Tier-0 Fast Eligibility Gate (`< 0.5 ms`, `0` tokens)**: Bypasses detached forks (`ctx.fork_origin()`), delegated child subagents (unless `evaluate_subagents: true`), empty/aborted turns, intentional and autonomous silence markers (`[SILENT]`, `NO_REPLY`, CJK silence sentinels, Unicode `Cf`-padded or bracket-spaced variants via `gateway.response_filters` + offline canonicalizer), and zero-evidence conversational turns.
  - **Tier-1 Deterministic Structural Verifier & Risk Signals (`< 2 ms`, `0` tokens)**: Separates language-agnostic Hard Flags (`T1_INVALID_REQUESTED_JSON`, `T1_TRUNCATED_UNCLOSED_FENCE`) from execution Risk Signals (`T1_SIGNAL_UNRESOLVED_TOOL_ERROR`, `T1_SIGNAL_FAILED_TEST_RUN`), with POSIX negative-probe `exit 1` exclusions (`grep`, `rg`, `diff`, `cmp`, `test`, `which`, `lsof`, `pgrep`, `git diff --quiet`) and within-turn retry-recovery tracking (`recovered_by_later_call`).
  - **Tier-2 Atomic Claim-vs-Evidence Grounding Judge (`reflexion_verifier`)**: Evaluates up to `8` atomic claims against $\mathcal{E}_t$ (`SUPPORTED`, `CONTRADICTED`, `UNSUPPORTED_FABRICATION`, `OMITTED_TOOL_FAILURE`, `NOT_EVIDENCE_BOUND`), merging Tier-1 Hard Flags with Tier-2 semantic findings so syntax faults and factual drift are repaired in a single reflection pass, while treating host redaction sentinels (`«redacted:...»`, `[REDACTED]`) as intentional redactions.
- **Self-Reflection, Monotonic Re-Verification Patcher & Coding Retry (`reflector.py`)**:
  - Bounded $M_{sr}$ reflection and rewrite loop (`1..2` iterations on `reflexion_reflector`) restricted strictly to facts in $\mathcal{E}_t$.
  - **Monotonic Re-Verification Gate**: Rejects empty/silence mutations, any remaining Tier-1 Hard Flags, excessive length drift (`0.25..2.5x`, exempted on JSON/fence repair), and streaming multi-bubble overflow (`SPLIT_EDIT_GUARD`), failing open safely so candidate patches never degrade an answer.
  - **In-Turn `pre_verify` Coding Retry**: Nudges the Actor ($M_a$) once (`attempt == 0`) with a zero-PII verbal reflection when unresolved test/execution failures remain on coding or held file-edit turns in `reconcile`/`hold` modes, settling clean retries as `patched` (`PRE_VERIFY_RETRY_RESOLVED`).
- **Cross-Interface Remediation & Four Execution Modes (`config.py`, `runtime.py`)**:
  - Pre-persistence remediation via `transform_llm_output` so both end-user surfaces and durable SQLite session transcripts (`state.db` + external memory sync + Codex runtime) store the grounded reply across Telegram, WhatsApp (Baileys & Cloud API), Discord, Slack, Matrix, Mattermost, Google Chat, Signal, SMS (Twilio), Email, iMessage (BlueBubbles/Photon), Ink TUI, Electron Desktop, Browser WebApp, ACP IDEs, Classic CLI (`hermes` REPL & `hermes -Q`), HTTP `/v1/chat/completions`, `/v1/responses`, `/v1/runs` (JSON & SSE), Inbound Webhooks, and Cron jobs.
  - Configurable `stream_mode`: `reconcile` (default, `hold_stream=False`), `hold` (strict pre-delivery `hold_stream=True` gate), `observe_only` (shadow verification + episodic memory without live rewrites), and `async_audit` (`0 ms` foreground LLM latency with bounded background worker pool and `on_session_finalize` drain).
  - Exact gateway live-streaming detection via `StreamingConfig.from_dict` + `display.platforms.<platform>.streaming` and `SAFE_RECONCILE_EDIT_CHARS` single-bubble edit caps (`discord: 1850`, `slack: 3400`, `google_chat: 3600`, `dingtalk: 3600`, `whatsapp: 3800`, `matrix: 3800`, `mattermost: 3800`, `telegram: 3900`).
- **Session-Scoped Episodic Verbal Memory (`episodic_memory.py`)**:
  - Sliding-window ($\Omega \le 3$ default, configurable `0..5`) verbal memory buffer with TTL expiry (`72h` default), `(reason_code, primary_tool)` deduplication, and `64 KiB` / `128`-bucket LRU bounds.
  - Injected via `pre_llm_call` (`{"context": ...}`) into Hermes's ephemeral per-turn `api_content` sidecar, preserving **100% system-prompt and historical KV-cache prefix hits**.
- **Closed 8-State KPI Algebra, Millisecond Timings & Reporting (`telemetry.py`, `reporter.py`, `storage.py`)**:
  - Partition-complete turn settlement equations (`turns_seen = skipped + evaluated`; `evaluated = clean + flagged + verifier_timeout + verifier_error`; `flagged = patched + reflected_only + rejected + reflector_timeout + reflector_error`) enforced atomically once per turn.
  - Per-stage and per-iteration wall-clock millisecond telemetry (`tier1_ms`, `verifier_ms`, `iter_ms=[...]`, `total_ms`) with rolling `mean`, `p50`, `p95`, and `max` latency percentiles.
  - Non-nested cross-process advisory file locking (`fcntl.flock` on POSIX, `msvcrt.locking` on Windows) with atomic `0o600` `kpi_snapshot.json` updates and `5 MiB` rotating `telemetry.jsonl`.
  - Interactive `/hermes-reflexion-stats` slash command (`busy_policy="dispatch"`), `hermes reflexion-stats` CLI subcommand, and standalone offline `reporter.py` supporting `summary`, `latency`, `reasons`, `memory`, and `report` views in `text`, `md`, and `json` formats.

### Security & Privacy
- **Two-Tier Parent-Bridged Secret Redaction**: Scrubs captured tool excerpts locally at ingress (`redact_sensitive_text(force=True)`) and invokes parent-bridged `ctx.redact_text` across assembled LLM prompts (`force=True`), transformed egress replies (`force=False`, honoring profile `security.redact_secrets` policy after stripping `<think>` blocks), and persisted verbal lessons (`force=True`), covering parent browser-vault secrets, secret sources, and sibling plugin redaction patterns even under `plugins.isolation: host`.
- **Zero-PII `warn`-Default Structured Logging**: Emits only static enum codes, platform identifiers, integer KPI counters, salted random turn-ID hashes, and millisecond floats — never logging raw prompts, responses, tool outputs, URLs, file paths, session slugs, or raw exception strings at any log level (`DEBUG..ERROR`).
- **Session Isolation, PII Scrubbing & Prompt-Injection Hardening**: Hashes `session_id` bucket keys on disk (`cross_session_memory: false` by default), scrubs URIs, emails, IP addresses, OS user home paths, `@handles`, IDs, tokens, and phone sequences, strips XML angle brackets (`<`/`>`), rejects lessons containing markdown link/image syntax, backticks, subshell command-substitution tokens, role-spoofing prefixes, or injection imperatives, wraps injected notes in low-privilege advisory framing, and strips any echoed `<reflexion-memory>` blocks via pre-Tier-0 fencing.
- **Sandboxed Slash Exports**: `_SilentArgumentParser` prevents `SystemExit` or stdio leakage on malformed arguments, and `/hermes-reflexion-stats --export` confines writes strictly to `<plugin-data>/exports/`, rejecting `..` traversal, symlinks, and reserved store/lock filenames.

### Architecture & Compatibility
- **Vanilla Hermes & `plugins.isolation: host` Ready**: Uses only public `hermes_cli/data/plugin_api.json` allowlisted imports and `PluginContext` v2 contracts, narrow `**kwargs`-free hook signatures (eliminating `conversation_history` IPC serialization overhead), and a `2.0s` monotonic per-profile config cache.
- **Unified Fail-Open Return Contract**: Returns `None` whenever no rewrite is applied (or when `split_edit_blocked`), preventing spurious `response_transformed=True` markers and duplicate streaming bubbles.
- **Hard Wall-Clock Deadline Waiter & Circuit Breaker**: Wraps `ctx.llm.complete_structured` in a bounded `BoundedSemaphore(4)` daemon waiter clamped below `0.5 * hook_callback_timeout` (while preserving `hook_callback_timeout <= 0` disabled semantics) plus a 3-strike `60s` consecutive-timeout circuit breaker.
- **Tooling-Only `pyproject.toml`**: Configures `ruff` and `pytest` without `[project]` or `[build-system]` tables so `pm/plugin_declarations.py` never triggers unnecessary `uv sync` workspace package builds.

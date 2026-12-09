# Reflexion `async_edit` Mode — Plan

| Version | Change summary |
|---|---|
| 20261209.13 | **Post-MVP hardening & `v0.1.5` release sync.** Modularized into `async_delivery.py` (isolating all optional `importlib.import_module("gateway.*")` accesses so `runtime.py` carries zero private core imports) and `llm_parse.py`. Replaced single `correction_note` with per-contradiction `corrections: list[str]` (egress-redacted via `bridge_redact(..., force=False)` and sentence/line-truncated within `CORRECTION_NOTE_MAX_CHARS = 400`). Added `_SESSION_TURN_EVENT` turn-generation capture so `register_post_delivery` chains behind `(cur_gen, bg_release)` without `generation=None` clobber and falls back to non-blocking `threading.Timer` direct sends. Added `AsyncFollowupTicket` truthful deferred KPI settlement (`patched` strictly on confirmed delivery; `reflected_only` + `ASYNC_FOLLOWUP_*` on suppression/failure, with atomic `attach_settlement`, persistent-session watchdog + in-flight grace, `CancelledError` safety, session-scoped `on_session_finalize`, and zero post-unload sends on `close()`). Gated soft-only, non-deliverable, and `plugins.isolation: host` (`ASYNC_EDIT_HOST_ISOLATION_UNSUPPORTED`) turns upstream to `PURPOSE_REFLECT_ONLY`, raised background wall-clock budget up to `MAX_ASYNC_TOTAL_BUDGET_MS = 24000` (`async_reflector_timeout_ms = 10000`, keeping foreground `reflector_timeout_ms = 6500` and `DEFAULT_STREAM_MODE = "reconcile"`), and synced all 23 settings in `plugin.yaml`. |
| 20261209.12 | **Minimal correction + mode-aware budget.** Follow-up now carries ONLY the model's **`correction_note`** *(historical MVP field; superseded by `corrections: list[str]` in `20261209.13`)*, not the full rewrite — the reflector was padding by re-grounding the whole answer (it even pulled in unrelated tool output). `correction_scope` config (`minimal` default / `full`); note capped at `CORRECTION_NOTE_MAX_CHARS`=400. Budget is now mode-dependent: `async_reflector_timeout_ms`=10000 (async_edit/async_audit) vs `reflector_timeout_ms`=6000 *(historical note; foreground shipped at `6500`)* — the earlier miss was a 6.5 s reflector timeout, not the gate. Length-drift gate KEPT (removing it cascaded into ~6 test scenarios that use it as the reject/retry trigger, and it wasn't the cause). Verified: reply `02:23:36` → correction `02:23:37` `via=post_delivery` `reflector_ms=4432`. |
| 20261209.11 | **Ordering fixed (shipped).** The reply is released only after post-turn background work (e.g. sim-guard review), so an immediate `ctx.post_message` overtook it and a fixed delay did NOT win the variable race. The correction is now delivered from the adapter's **one-shot post-delivery callback** (the seam `run_goals` uses), registered in `post_llm_call`, fired after delivery. Verified from log: reply `01:45:52`, correction `01:45:53` `via=post_delivery` (`message_id=17622`). Wording neutralized → `✏️ Correction to my previous message:` (dropped "Slight"). Private seam (`gateway.run` / `gateway.plugin_messages` / `adapter._active_sessions`) guarded with a direct-post fallback; documented exception in the plugin's validator test. Commit `4556b25`. |
| 20261209.10 | **Ordering defect found.** Correction bubble arrived *before* the reply. Root cause (from `agent.log`): the reply is delivered ~8 s after turn-end (held through sim-guard background review) while `ctx.post_message` sends immediately. A fixed `correction_followup_delay_ms` (2000 ms) did not fix it — the release time is variable, so no constant delay reliably wins. |
| 20261209.09 | **Plugin-only `async_edit` MVP shipped (no core patch).** Background verify→reflect→patch; on a **hard** `EVIDENCE_CONTRADICTION` post a decorated follow-up (`correction_followup_template`), gated to hard codes only / deliverable platforms / `async_edit_max_age_ms`. New config `correction_show_latency`, `correction_followup_template`, `async_edit_max_age_ms`, `correction_followup_delay_ms`; `♻️ corrected[ in Nms]` marker; 9 unit tests. Commits `1273ae4`, `b6a28e6`. Deferred: edit-in-place + persist rewrite (Tasks 1/1b). |
| 20261209.08 | **Task 0 spike complete.** Delivered ids (all segments) live in `StreamConsumer` (`_message_id`, `_last_segment_delivery`), not exposed → bridge via existing per-session state (`run_agent_cache._session_state`) + clean `ctx.edit_reply(turn_id, text)`. Persist key = `turn_id` (assistant rows lack ids; persistence is pre-send). Edit windows: Telegram none / WhatsApp 15m / **Discord none (rate-limited)** / **Slack admin 1m–1w**. All de-risked. |
| 20261209.07 | Lock open items: persist rewrite = **post-patch turns only** (`turn_id` added going forward); memory/compression drift **accepted** (raw-row only); auto-edit **only on hard `CONTRADICTED`/`EVIDENCE_CONTRADICTION`** (soft `UNSUPPORTED_FABRICATION` never auto-edits); per-platform edit caps confirmed in spike; latency shown **raw** (`♻️ corrected in {ms}ms`). |
| 20261209.06 | Lock decisions: **persist the correction** to the core store (new scoped rewrite API; requires storing `turn_id` on assistant rows), **decorated follow-up bubble** on non-editable surfaces, **larger async budget**, **edit all segments**, **concurrency capacity plan**, **scope edit/persist APIs**, **strip marker from store + prompt history** (display-only), **durable idempotency**. |
| 20261209.05 | Platform edit time windows verified: **Telegram** = no documented cap for bot-edited own messages (~48h "optimal" guidance); **WhatsApp** = **15-min hard cap** (server-side). Corrections are text-only. `async_edit_max_age_ms` guards staleness; refused/expired edits fall back to a new bubble. |
| 20261209.04 | `async_edit` is the **default** stream mode (`DEFAULT_STREAM_MODE`); config default and zero-config resolution follow. |
| 20261209.03 | Add per-platform edit-capability matrix; route edit through `plugin_messages.edit` so per-platform fallback is automatic. |
| 20261209.02 | Vendor the Hermes-core edit capability as a patch in this repo (PR upstream later); two-path behavior (edit existing bubble if capability present, else emit a new bubble); add `♻️ corrected in {ms}ms` time-to-correct flag. |
| 20261209.01 | Initial `async_edit` stream mode + `♻️ corrected` marker plan. |

> **For Hermes:** Implement task-by-task. Plugin repo: `~/.hermes/plugins/hermes-reflexion` (`github.com/tsella/hermes-reflexion`). Core changes are **vendored here as a patch** under `patches/` and applied locally now; a PR to Hermes core follows later.

**Goal:** Add `async_edit` as the **default** stream mode: verify a reply *after* delivery (zero foreground wait) and, on a detected contradiction, correct the message — **edit in place** where the surface allows, otherwise post a **decorated follow-up** ("✏️ Correction to my previous message: …"). The correction is **persisted** (the agent's memory matches what the user sees) and the `♻️ corrected` marker is **display-only** (stripped from the store and from prompt history).

**Architecture:** `reconcile`/`hold` produce `patched_text` synchronously inside `on_transform_llm_output` and return it to the host. `async_audit` verifies in the background with `force_reflection_only=True` (no patch). `async_edit` = deliver original now → run the **full** verify→reflect→gate pipeline in a larger background budget → on `patched_text`: (1) persist the corrected text (sans marker) to the core store, (2) edit every delivered segment (with marker) or post a decorated follow-up, all through one **scoped** seam that degrades per platform and skips surfaces with no delivery channel.

**Tech Stack:** Python 3.14, Hermes plugin hooks, `gateway/plugin_messages.py`, `hermes_state.py`, per-platform `adapter.edit_message`, pytest (`~/.hermes/cache/scratch/rfx-venv`).

---

## Implementation status (as shipped in `v0.1.5`, 2026-12-09)

The **plugin-only follow-up path is live and production-hardened**; the **core-patch path (Tasks 1/1b — edit-in-place + persist rewrite) remains intentionally deferred** (zero core patches required on vanilla `hermes-agent`).

> **Reconciliation with earlier historical sections below:** Earlier spike notes below reference `DEFAULT_STREAM_MODE = "async_edit"`, `correction_note: str`, `reflector_timeout_ms = 6000`, and `messaging.py`. As shipped in `v0.1.5`:
> - **`DEFAULT_STREAM_MODE = "reconcile"`** remains the zero-config default (so pre-persistence `state.db` transcript purity stays default until core Tasks 1/1b exist); `stream_mode: "async_edit"` is an explicit opt-in mode declared across `constants.py`, `config.py`, and `plugin.yaml` (`23` total settings).
> - **`corrections: list[str]`** in `REFLECTOR_PATCH_SCHEMA` supersedes the single `correction_note` string (one concise factual sentence per `EVIDENCE_CONTRADICTION` item, egress-redacted via `bridge_redact(..., force=False)` and sentence/line-truncated within `CORRECTION_NOTE_MAX_CHARS = 400`).
> - **Timeouts & background budget:** Foreground `reflector_timeout_ms = 6500` (`total_budget_ms = 12000`), background `async_reflector_timeout_ms = 10000`, and background turn budget scales up to `MAX_ASYNC_TOTAL_BUDGET_MS = 24000` independent of foreground `0.5 * hook_callback_timeout`.
> - **Module boundary:** Isolated in `async_delivery.py` (keeping `runtime.py` free of private `gateway.*` imports).

Shipped & verified (**91 tests pass**, `VERDICT: CLEAN — 0 P0, 0 P1, 0 P2`):

- **Mode & upstream token discipline.** `async_edit` delivers the original immediately (`0 ms` foreground LLM wait) and runs verification in the background pool. Soft-only (`UNSUPPORTED_FABRICATION`), non-deliverable (`cron`, `api_server`, `subagent`, `headless`), channel-less, and `plugins.isolation: host` (`RemotePluginContext`) turns switch upstream to `PURPOSE_REFLECT_ONLY` (saving full patch rewrite tokens) and settle truthfully as `reflected_only` (`ASYNC_FOLLOWUP_SOFT_ONLY`, `ASYNC_FOLLOWUP_NON_DELIVERABLE`, `ASYNC_FOLLOWUP_UNAVAILABLE`, plus warn-once `ASYNC_EDIT_HOST_ISOLATION_UNSUPPORTED` under host isolation).
- **Generation-safe post-delivery ordering (`async_delivery.py`).** Captures `_SESSION_TURN_EVENT` (`_hermes_run_generation`) on the hook thread via `resolve_post_delivery` and chains behind Hermes core's `(cur_gen, bg_release)` slot in `register_post_delivery` without `generation=None` clobber. Falls back to `dispatch_direct_correction`, offloading `correction_followup_delay_ms > 0` onto a daemon `threading.Timer` instead of blocking worker threads.
- **Truthful single-commit KPI lifecycle (`AsyncFollowupTicket`).** `OUTCOME_PATCHED` (`ASYNC_FOLLOWUP_POST_DELIVERY` / `ASYNC_FOLLOWUP_DIRECT`) is committed **only** after confirmed `ok=True` follow-up delivery; send failures, staleness (`> async_edit_max_age_ms`), empty notes, uninvoked post-delivery callbacks (bounded `POST_DELIVERY_WAIT_S` watchdog with `POST_DELIVERY_INFLIGHT_GRACE_S` active-send protection), `asyncio.CancelledError`, session-scoped `on_session_finalize`, and `runtime.close()` settle `OUTCOME_REFLECTED_ONLY` (`ASYNC_FOLLOWUP_*`) atomically once with zero post-unload sends and zero raw `error` / `message_id` leakage in logs.
- **Wording & marker.** `✏️ Correction to my previous message:\n\n{body}` (validated for `{body}` placeholder) with `♻️ corrected[ in Nms]`.
- **Private-seam containment.** All optional `gateway.session_context`, `gateway.plugin_messages`, and `gateway.run` imports live strictly inside `async_delivery.py` behind `importlib.import_module` and `try/except`, with `validate_plugin_dir` reporting `ok=True, failures=[], isolation.verdict="host"`.
- **Still open (future Hermes core PR, Tasks 1/1b).** Edit-in-place (`ctx.edit_reply`), persisted row rewrite (`update_assistant_message`), and prompt-history marker stripping.

**Clean long-term fix:** a small core patch exposing the seam (e.g. `ctx.post_message_after_delivery(text)`, or adding the modules to `plugin_api.json`) removes the private imports and survives updates.

---

## Locked decisions (from review)

1. **Edit core (persist).** The background correction also rewrites the persisted assistant turn, so history/memory matches the visible message. Needs a new **scoped** core API `ctx.update_assistant_message(turn_id, text)` and `turn_id` stored on assistant rows (today rows carry no `turn_id` — `hermes_state.py` grep is empty; confirm in spike).
2. **Bigger core patch accepted.** Expose `message_id` to a hook + add edit/persist APIs; vendored as one patch.
3. **Increase budget.** `async_edit` gets its own larger verify+reflect+gate+edit budget; raise the `on_session_finalize` drain cap so an in-flight edit isn't guillotined.
4. **Edit all segments.** Multi-part replies (Telegram 4096 splits) → edit every segment id, not just one.
5. **Decorated follow-up** on non-editable surfaces / no id / refused edit: post `✏️ Slight correction to my previous message:\n\n<corrected>` (configurable template). Skip surfaces with no delivery channel (api_server/cron/headless).
6. **Concurrency capacity plan** (default = every turn): bounded worker pool, bounded queue, per-session serialization, backpressure + telemetry on saturation, skip non-interactive sessions.
7. **Scope the APIs.** `edit_message`/`update_assistant_message` may only touch the bot's own messages in the bound chat/session; validate id ownership; reject cross-session.
8. **Filter the marker.** `strip_correction_marker()` removes `♻️ corrected[ in Nms]`; persisted text and prompt history never contain it (display-only).
9. **Wrong-first UX accepted** (async_edit shows original, flips later).
10. **Durable idempotency** — per-turn "corrected" flag in the state DB (recovery-safe), not in-memory.

---

## Core capability gap (why a vendored patch)

Editing/persisting the *host-delivered* turn from a plugin needs, none of which exist today:
- **Delivered `message_id`**: `agent/turn_finalizer.py:526` transform payload = `response_text, session_id, model, platform, turn_id` (no id); `on_stream_end` (`stream_delivery.py:428`) carries only `final_text, finished, error`; id lives in `stream_consumer._message_id` (`:203/290`).
- **Edit-by-id**: `hermes_cli/plugins_context.py:495` has only `post_message` (posts new).
- **Persist rewrite**: `hermes_state.py:420 append_message` only appends; no update-by-turn; rows don't carry `turn_id`.
- **Prompt-history read** is `hermes_state.py:449 get_messages` / `:461 get_messages_as_conversation` → the natural place to strip the marker.

**Decision:** vendor all of the above as `patches/0001-hermes-core-plugin-edit-message.patch` (+ `scripts/apply_core_patch.sh`); apply locally, PR upstream later. Runtime probe `hasattr(ctx, "edit_message")` keeps the plugin working (follow-up-bubble mode) when the patch is absent.

---

## Correction seam — three outcomes: `edited` / `followed_up` / `skipped`

```
apply_correction(ctx, session_id, turn_id, segment_ids, corrected_text, elapsed_ms):
    persist_corrected(ctx, session_id, turn_id, strip_marker(corrected_text))   # decisions 1+8, scoped (7)
    shown = corrected_text + marker(elapsed_ms)                                  # "♻️ corrected[ in Nms]"
    if callable(getattr(ctx, "edit_message", None)) and segment_ids:
        r = ctx.edit_message(segment_ids, shown)         # all segments (4), scoped (7)
        if r.get("all_edited"):
            return "edited"
    if callable(getattr(ctx, "post_message", None)) and can_deliver(platform):
        ctx.post_message(decorate_followup(shown))       # decision 5
        return "followed_up"
    return "skipped"                                     # api_server / cron / headless
```

- `persist_corrected` always runs first (memory matches reality) — but only when `update_assistant_message` exists (else skip silently, log).
- `can_deliver(platform)` is False for `api_server`, `cron`, `subagent`, headless → `skipped` (no channel to reach the user).
- Telemetry records `edited` / `followed_up` / `skipped`.

## Marker (display-only) + time-to-correct flag

- `CORRECTION_MARKER = "♻️ corrected"`; `correction_show_latency` (default **true**) → `"♻️ corrected in {ms}ms"`.
- **Display-only:** `strip_correction_marker()` (regex over both variants) is applied at (a) persistence for async_edit, (b) `get_messages` prompt-history assembly, (c) memory/compression input. The model never sees the marker; the user always does on a correction.
- `ms` (shown **raw**, e.g. `♻️ corrected in 2300ms`): reconcile = foreground verify+reflect; async_edit = delivery→edit-applied.

## Per-platform edit-capability matrix (verified in core)

**Editable:** Telegram `telegram/adapter.py:3542`, WhatsApp `whatsapp/adapter.py:1234`, Discord `discord/adapter.py:3188`, Slack `slack/adapter.py:2368`, Matrix `matrix/adapter.py:1319`, Google Chat `google_chat/adapter.py:1195`, Mattermost `mattermost/adapter.py:307`, Buzz `buzz/adapter.py:869`.
**Not editable** (`SUPPORTS_MESSAGE_EDITING=False`): Signal `signal/adapter.py:185`, BlueBubbles `bluebubbles/adapter.py:127`, Photon `photon/adapter.py:680` → **decorated follow-up**.
**No delivery channel:** `api_server`, `cron`, `subagent`, headless → **skipped**.
**Default:** `base.py:2602` edit returns `success=False` → treated as "can't edit" → follow-up.

## Edit time windows (server-enforced)

- **Telegram:** no documented cap for bot-edited own messages (~48h "optimal" guidance); adapter enforces none; text-only.
- **WhatsApp (Baileys):** **15-min hard cap** server-side; bridge `/edit` (`scripts/whatsapp-bridge/bridge.js:976`, `edit: key`) enforces nothing; refusal → follow-up. Text-only.
- **Implication:** corrections land in seconds (well in-window); `async_edit_max_age_ms` < 15 min guards staleness; expiry/refusal → decorated follow-up. Never correct media.

---

## Current state (verified, file:line)

Plugin `~/.hermes/plugins/hermes-reflexion`:
- `constants.py:25` `STREAM_MODES`; `:28` `DEFAULT_STREAM_MODE="reconcile"`; `:124-132` `OUTCOME_*`.
- `config.py:204` `stream_mode`; `:226` `_as_choice(..., STREAM_MODES)`.
- `runtime.py:1887` `on_transform_llm_output(...)`; `:1461-1467` `reflection_only=True` for `observe_only`/`async_audit`; `:2024` async_audit early-return; `:2048/2070` reconcile full pipeline returns `patched_text`.
- `runtime.py:1548` `_submit_async_audit` (background, `force_reflection_only=True`); `:164` `ASYNC_AUDIT_MAX_WORKERS=2`; `:165` `ASYNC_AUDIT_MAX_PENDING=32`; `:166` `ASYNC_AUDIT_FINALIZE_CAP_MS=5000`.
- `reflector.py:711` reflection-only → `patched_text=None`; full patch → `patched_text`.
- `__init__.py:95-113` 8 hooks.

Core `~/.hermes/hermes-agent`: `agent/turn_finalizer.py:526`, `hermes_cli/plugins_context.py:495`, `gateway/plugin_messages.py:134/147`, `gateway/stream_consumer.py:203/290`, `agent/stream_delivery.py:428`, `hermes_state.py:420/449/461`.

---

## Tasks

### Task 0 — Spike: prove the full loop ✅ DONE (findings below)
Confirm, on a live Telegram + WhatsApp session: (a) the delivered `message_id` is reachable at a hook we can use and the **hook ordering** (`on_stream_end` vs `post_llm_call`) lets the background job get it in time; (b) all **segment ids** are obtainable; (c) `adapter.edit_message` accepts a plugin-supplied id; (d) whether assistant rows can be keyed by `turn_id` (or need content-hash) for the persist rewrite. **Deliverable:** findings + confirmed injection points. This is load-bearing for Tasks 1/4/5.

### Task 1 — Core patch A: expose id + scoped edit
**Files (core):** `gateway/stream_consumer.py`, `agent/stream_delivery.py:428` (add `message_id` + `segment_ids` to the delivery signal / hook payload); `hermes_cli/plugins_context.py` add `edit_message(segment_ids, text)`; `gateway/plugin_messages.py` edit-all-segments wrapper; `plugin_api.json` allowlist.
**Scope (decision 7):** reject ids not belonging to the bound chat/session; only bot-sent messages.
**TDD:** hook carries ids; edit edits all segments; cross-session id rejected. Vendor into `patches/`.

### Task 1b — Core patch B: persist rewrite + marker strip
**Files (core):** `hermes_state.py` — store `turn_id` on assistant rows at `append_message`; add `update_assistant_message(session_id, turn_id, text)`; strip marker in `get_messages`/`get_messages_as_conversation`; `hermes_cli/plugins_context.py` add `update_assistant_message` (scoped). 
**TDD:** row persists with `turn_id`; update rewrites exactly that row; `get_messages` returns text without marker; scoped (wrong session rejected). Vendor into patch.

### Task 2 — Plugin: capability probe + `apply_correction` seam
New `messaging.py`: `apply_correction` (three outcomes), `strip_correction_marker`, `decorate_followup`, `can_deliver`.
**TDD:** edit-all-segments → `edited`; no id/non-editable → `followed_up` (decorated); api_server/cron → `skipped`; persist called with stripped text; marker stripped from stored text; scoped calls.

### Task 3 — Plugin: register `async_edit` mode + DEFAULT + config
`constants.py` (`"async_edit"`, `DEFAULT_STREAM_MODE="async_edit"`, `OUTCOME_ASYNC_EDITED`, `CORRECTION_MARKER`); `config.py` (`stream_mode="async_edit"` default; `correction_show_latency`, `correction_followup_template`, `async_edit_verifier_timeout_ms`, `async_edit_reflector_timeout_ms`, `async_edit_total_budget_ms`, `async_edit_max_age_ms`, `async_edit_max_workers`); `plugin.yaml`.
**TDD:** zero-config resolves `async_edit`; keys round-trip; garbage rejected.

### Task 4 — Plugin: async_edit delivery path
In `on_transform_llm_output` (`stream_mode=="async_edit"`): return original immediately; stash `segment_ids`, `turn_id`, `session_id`, `delivered_at_ms` on `_TurnState`; defer to `on_post_llm_call`.
**TDD:** zero foreground verify; ids + turn_id captured.

### Task 5 — Plugin: background patch worker (bigger budget)
`on_post_llm_call` submits a background job (`_run_verification_pipeline(force_reflection_only=False)` under `async_edit_total_budget_ms`); on `patched_text` → `apply_correction(...)`. Durable idempotency (state DB `turn_id` flag); honor `async_edit_max_age_ms`.
**Auto-edit gate (decision):** only act when the verdict carries a **hard** `CONTRADICTED`/`EVIDENCE_CONTRADICTION` code; a soft `UNSUPPORTED_FABRICATION` never auto-edits (reflection/lesson only, no visible change).
**TDD:** fabricate → `edited`/`followed_up` + persisted corrected; clean → no-op; soft-only finding → no edit; timeout → no-op; already-corrected (recovery) → no double; stale → skip.

### Task 6 — Plugin: reconcile marker + strip-on-read
On reconcile patch (`runtime.py:2070`) append marker to the **returned/delivered** text; ensure `get_messages` strip (Task 1b) keeps it out of prompt history. Idempotent.
**TDD:** delivered has marker; stored/history does not; no double.

### Task 7 — Concurrency & capacity (decision 6)
Raise `ASYNC_AUDIT_MAX_WORKERS`/`MAX_PENDING` (or separate async_edit pool); per-session serialization; backpressure with `SKIP_ASYNC_QUEUE_SATURATED` telemetry; skip non-interactive (cron/subagent/headless/api_server).
**TDD:** saturation skips + logs; cron/subagent never enqueue.

### Task 8 — Telemetry, stats, docs
Record `edited`/`followed_up`/`skipped`, latency, persist success; `/hermes-reflexion-stats`; update `README.md`, `CHANGELOG.md`, `plugin.yaml`.

### Task 9 — Suite + live reload
Full pytest green; reload; live Telegram false-claim → edited + marker + persisted; Signal → decorated follow-up; restore nothing (default is async_edit).

---

## Task 0 spike findings (2026-12-09)

**Q1 — Delivered `message_id` (+ segments) reachability. ✅ Located, not exposed.**
- Delivered id and **all segment ids** live on the gateway `StreamConsumer`: `_message_id` (`stream_consumer.py:203/764`) and `_last_segment_delivery = (message_id, created_ts, prior_text, prior_ids)` + `_segment_preview_message_ids` (`:488/767`) — so multi-segment ids are available.
- Not bridged to plugin hooks today (`on_stream_end` = `final_text, finished, error`; `HERMES_SESSION_MESSAGE_ID` contextvar is the *user's* message, not the bot's).
- **Bridge:** a **per-session state object already exists** — `run_agent_cache._session_state(session_key)` (`.conversation`, `.persistent`, …). Add a `turn_id → delivered_message_ids` field written when the consumer adopts the message; read via the bound session key. Prefer a session registry over a task-local ContextVar (consumer and turn may run in different async tasks). **Cleanest API:** core exposes `ctx.edit_reply(turn_id, text)` resolving ids internally — the plugin never touches raw ids.

**Q2 — Persist rewrite keying. ✅ Feasible via `turn_id`.**
- Assistant rows carry no delivered id today; `platform_message_id` is stamped only on the **user** row (`session_persistence.py:511`, `role=="user"`), and persistence runs **pre-send**, so the id isn't known at write time anyway.
- `turn_id` **is** threaded through finalize (`turn_finalizer.py:478/524/550`). Store `turn_id` on the assistant row at persist; add `update_assistant_message(session_id, turn_id, text)` (no `UPDATE messages` exists — new method) and strip the marker in `get_messages` (`hermes_state.py:449`).
- In-process confirmed (`gateway/run_background.py:117` → `agent.run_conversation`), so a session-keyed registry is reachable from both sides.

**Q3 — Per-platform edit windows.** Telegram: none documented. WhatsApp: **15 min** hard. **Discord: none (rate-limited only).** **Slack: default none but admin-configurable 1 min–1 week**, + 4,000-char `chat.update` cap. Matrix / Google Chat / Mattermost / Buzz: verify at impl (none known to hard-cap). → keep `async_edit_max_age_ms` conservative (< 60 s; corrections are seconds anyway) so a tight Slack workspace cap can't bite.

**Net:** all three de-risked. Core patch scope confirmed: (a) session-state `turn_id→message_ids` field written at delivery; (b) scoped `ctx.edit_reply(turn_id, text)`; (c) `turn_id` on assistant rows + scoped `update_assistant_message`; (d) marker strip in `get_messages`. One detail to nail in Task 1: exactly where the `turn_id→message_ids` map is written (consumer adopt vs a post-delivery callback).

## Files likely to change
**Plugin:** `constants.py`, `config.py`, `runtime.py`, `reflector.py`, new `messaging.py`, `plugin.yaml`, `README.md`, `CHANGELOG.md`, `tests/*`.
**Vendored core patch:** `patches/0001-hermes-core-plugin-edit-message.patch`, `scripts/apply_core_patch.sh`.
**Core (patch target):** `gateway/stream_consumer.py`, `agent/stream_delivery.py`, `hermes_cli/plugins_context.py`, `gateway/plugin_messages.py`, `hermes_state.py`, `plugin_api.json`.

## Tests / validation
Mode default; async_edit zero-foreground; edit-all-segments; followed-up on non-editable; skipped on api_server/cron; persist corrected + marker-stripped store/history; scoped id rejection; durable idempotency; staleness; concurrency saturation; reconcile marker stripped from history; live Telegram (edit) + Signal (follow-up) + a cron turn (skipped).

## Risks / tradeoffs / open questions (refreshed)
- **`turn_id` on rows:** rows don't carry `turn_id` today; the persist rewrite adds it (new rows only). **Accepted:** store-side correction applies to **post-patch turns only**; pre-patch turns get delivery-only correction. Confirm keying in spike.
- **Memory/compression drift — ACCEPTED:** correcting the raw row does **not** rewrite already-materialized summaries/embeddings; scope is the raw conversation row only. Long-term memory may keep the wrong text — accepted.
- **Persistence race:** a concurrent next-turn read during the rewrite could see old/new; update is small+atomic per row — acceptable, but serialize per session.
- **api_server / cron:** no delivery channel → `skipped` (no user-visible correction). Accepted.
- **False-positive corrections — mitigated by decision:** auto-edit fires **only on a hard `CONTRADICTED`/`EVIDENCE_CONTRADICTION`**; soft `UNSUPPORTED_FABRICATION` never auto-edits (reflection/lesson only). Monotonic gate still applies. User accepted wrong-first UX.
- **Per-platform caps unverified** beyond Telegram/WhatsApp: verify Discord/Slack/Matrix/Google Chat/Mattermost/Buzz edit windows in the spike.
- **Vendored patch drift:** one `.patch`, `git apply --check` after Hermes updates; `hasattr` probe → graceful follow-up mode if absent.
- **Cost:** default-on-every-turn + larger budget = more aux tokens/LLM calls; concurrency plan must cap spend.
- **Follow-up re-entrancy:** the correction follow-up is posted via `ctx.post_message` (not a new turn) so it isn't re-verified — confirm it can't trigger a recursive correction.
- **Marker strip robustness:** regex must cover `♻️ corrected`, `♻️ corrected in Nms`, and localized variants.
- **Latency display — DECIDED:** raw `♻️ corrected in {ms}ms` (e.g. `♻️ corrected in 2300ms`).

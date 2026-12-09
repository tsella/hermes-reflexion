# Reflexion `async_edit` Mode — Plan

| Version | Change summary |
|---|---|
| 20261209.05 | Platform edit time windows verified: **Telegram** = no documented cap for bot-edited own messages (~48h "optimal" guidance); **WhatsApp** = **15-min hard cap** (server-side). Corrections are text-only. `async_edit_max_age_ms` guards staleness; refused/expired edits fall back to a new bubble. |
| 20261209.04 | `async_edit` is the **default** stream mode (`DEFAULT_STREAM_MODE`); config default and zero-config resolution follow. |
| 20261209.03 | Add per-platform edit-capability matrix (Telegram/WhatsApp/Discord/Slack/Matrix/Google Chat/Mattermost/Buzz editable; Signal/BlueBubbles/Photon not); route edit through `plugin_messages.edit` so per-platform fallback is automatic. |
| 20261209.02 | Vendor the Hermes-core edit capability as a patch in this repo (PR upstream later); two-path behavior (edit existing bubble if capability present, else emit a new bubble); add `♻️ corrected in {ms}ms` time-to-correct flag. |
| 20261209.01 | Initial `async_edit` stream mode + `♻️ corrected` marker plan. |

> **For Hermes:** Implement task-by-task. Plugin repo: `~/.hermes/plugins/hermes-reflexion` (`github.com/tsella/hermes-reflexion`). Core changes are **vendored here as a patch** under `patches/` and applied locally now; a PR to Hermes core follows later.

**Goal:** Add `async_edit` as the **default** stream mode: it verifies a reply *after* delivery (zero foreground wait) and, on a detected contradiction, corrects the already-sent message. Correction is applied **in place** when the messaging surface can edit, otherwise as a **new bubble**. Every correction carries a `♻️ corrected` marker (optionally `♻️ corrected in {ms}ms`).

**Architecture:** `reconcile`/`hold` produce `patched_text` synchronously inside `on_transform_llm_output` and return it to the host, which edits the delivered bubble. `async_audit` verifies in the background but with `force_reflection_only=True`, so it never produces `patched_text`. `async_edit` = deliver original now → run the **full** verify→reflect→gate pipeline in the background (`reflection_only=False`) → if it yields `patched_text`, apply the correction through a single "edit-or-new-bubble" seam that degrades per platform.

**Tech Stack:** Python 3.14, Hermes plugin hooks, `gateway/plugin_messages.py`, per-platform `adapter.edit_message`, pytest (`~/.hermes/cache/scratch/rfx-venv`).

---

## Core capability gap (why a vendored patch)

Editing the *host-delivered* message from a plugin needs (a) the delivered `message_id` and (b) an edit-by-id API. Today neither is exposed:
- `agent/turn_finalizer.py:526` `apply_llm_output_transform` payload = `response_text, session_id, model, platform, turn_id` — **no message_id**.
- `hermes_cli/plugins_context.py:495` only has `post_message` (posts a *new* message); no edit-by-id.
- Delivered `message_id` lives in gateway `stream_consumer` (`stream_consumer.py:203/290`); `on_stream_end` payload (`stream_delivery.py:428`) carries only `final_text, finished, error`.

**Decision:** carry the required core change as `patches/0001-hermes-core-plugin-edit-message.patch` in this repo, apply locally, PR upstream later. The plugin **detects at runtime** whether the capability exists (`hasattr(ctx, "edit_message")`), so it works with or without the patch.

---

## Two-path correction seam (edit vs new bubble)

Single helper, used by both `reconcile`-marker and `async_edit`:

```
apply_correction(ctx, delivered_message_id, corrected_text, elapsed_ms):
    text = corrected_text + marker(elapsed_ms)          # "♻️ corrected[ in Nms]"
    if callable(getattr(ctx, "edit_message", None)) and delivered_message_id:
        r = ctx.edit_message(delivered_message_id, text)   # core patch path
        return "edited" if r.get("edited") else "posted"    # plugin_messages falls back to send
    ctx.post_message(text)                                  # no patch → new bubble
    return "posted"
```

- **Capability present** → edit the existing bubble; `plugin_messages.edit` already falls back to a fresh send when the surface can't edit, so per-platform behavior is automatic.
- **Capability absent** → `ctx.post_message` new bubble.
- Telemetry records `edited` vs `posted`.

## Per-platform edit-capability matrix (verified in core)

**Editable** (has `edit_message`): Telegram `plugins/platforms/telegram/adapter.py:3542`, WhatsApp `whatsapp/adapter.py:1234`, Discord `discord/adapter.py:3188`, Slack `slack/adapter.py:2368`, Matrix `matrix/adapter.py:1319`, Google Chat `google_chat/adapter.py:1195`, Mattermost `mattermost/adapter.py:307`, Buzz `buzz/adapter.py:869`.

**Not editable** (`SUPPORTS_MESSAGE_EDITING = False`): Signal `signal/adapter.py:185`, BlueBubbles `bluebubbles/adapter.py:127`, Photon `photon/adapter.py:680`.

**Default:** `gateway/platforms/base.py:2602` `edit_message` + `plugin_messages._supports_edit` treats missing override as "can't edit" → fresh send. So on non-editable surfaces a correction always arrives as a new bubble regardless of the core patch.

## Edit time windows (server-enforced — async_edit must respect)

- **Telegram:** Bot API `editMessageText` — a bot editing its **own** messages has **no documented hard time limit** (guidance cites ~48h as the "optimal" window). Adapter enforces none; seconds-later async edits are always safe. Only **text** is editable (not media).
- **WhatsApp (Baileys):** **15-minute hard cap** server-side — edits older than 15 min are refused. The bridge `/edit` (`scripts/whatsapp-bridge/bridge.js:976`, `edit: key`) and the adapter enforce nothing; a refused edit returns `success=False` → the two-path seam falls back to a **new bubble**. Text-only; media can't be edited.
- **Implication:** async_edit corrections land within seconds, so both are comfortably in-window. Set `async_edit_max_age_ms` below the tightest cap (WhatsApp 15 min) as a staleness guard, and rely on edit-fail→new-bubble for anything later. Never attempt to correct a media message.

## `♻️ corrected` marker + time-to-correct flag

- `CORRECTION_MARKER = "♻️ corrected"`.
- New config `correction_show_latency: bool` (default **true**): when on, marker = `"♻️ corrected in {ms}ms"`.
- **reconcile:** `ms` = foreground verify+reflect time (from turn start `t0_ns` to patch produced).
- **async_edit:** `ms` = delivery→edit-applied time (background pipeline + edit round-trip).
- Marker appended **once**, idempotent (never double-appended).

---

## Current state (verified, file:line)

Plugin `~/.hermes/plugins/hermes-reflexion`:
- `constants.py:25` `STREAM_MODES=("reconcile","hold","observe_only","async_audit")`; `:28` `DEFAULT_STREAM_MODE="reconcile"`; `:124-132` `OUTCOME_*`.
- `config.py:204` `stream_mode`; `:226` validated by `_as_choice(..., STREAM_MODES)`.
- `runtime.py:1887` `on_transform_llm_output(*, response_text, session_id, model, platform, turn_id) -> str|None`; `:1461-1467` `reflection_only=True` for `observe_only`/`async_audit`; `:2024` async_audit early-return (`fail_open_return`); `:2048/2070` reconcile calls `_run_verification_pipeline(force_reflection_only=False)` and returns `patched_text`.
- `runtime.py:1548` `_submit_async_audit(...)` → background `_run_verification_pipeline(force_reflection_only=True)` (discards patch).
- `reflector.py:711` reflection-only returns `patched_text=None`; full patch path returns `patched_text`.
- `__init__.py:95-113` 8 hooks incl. `transform_llm_output`, `post_llm_call`, `on_session_finalize`.

Core `~/.hermes/hermes-agent` (target of the vendored patch): `agent/turn_finalizer.py:526`, `hermes_cli/plugins_context.py:495`, `gateway/plugin_messages.py:134/147`, `plugins/platforms/telegram/adapter.py:3542`, `gateway/stream_consumer.py:203/290`, `agent/stream_delivery.py:428`.

---

## Tasks

### Task 0 — Spike: capture + edit the delivered message id
Prove the plumbing end-to-end before building the mode. Log what `on_stream_end`/`post_llm_call` can see; post one message via `ctx.post_message` to learn the id shape; confirm `adapter.edit_message` accepts a plugin-supplied id. **Deliverable:** findings note + confirmed injection point for `message_id`.

### Task 1 — Core patch: expose `message_id` + `ctx.edit_message` (vendored)
**Objective:** Author the core change and vendor it as a patch in this repo.
**Files (core, then vendored):**
- Modify core: `gateway/stream_consumer.py` (carry `_message_id` into the turn-end signal), `agent/stream_delivery.py:428` (add `message_id=` to `on_stream_end` payload) **or** `post_llm_call` (whichever Task 0 proves clean).
- Modify core: `hermes_cli/plugins_context.py` (add `edit_message(message_id, text)` / `aedit_message`) delegating to `gateway/plugin_messages.py` `edit(...)`; add `edit_by_id` wrapper; allowlist in `plugin_api.json`.
- Create: `patches/0001-hermes-core-plugin-edit-message.patch` (unified diff of the above) + `scripts/apply_core_patch.sh`.
**Steps (TDD):** core test that `on_stream_end` carries the id and `ctx.edit_message` edits the bound chat (fallback on non-editable adapter); generate the patch; apply locally; rerun.
**Verify:** patch applies cleanly to `~/.hermes/hermes-agent`; `ctx.edit_message` works live on Telegram.

### Task 2 — Plugin: capability probe + `apply_correction` seam
**Objective:** The two-path helper with graceful degradation.
**Files:** new `runtime.py` helper (or `messaging.py`) + tests.
**Steps (TDD):**
1. Test: `ctx.edit_message` present + id → calls edit, returns `"edited"`; adapter refuses → `"posted"`.
2. Test: `ctx.edit_message` absent → `ctx.post_message` called, returns `"posted"`.
3. Test: marker appended once; latency suffix per `correction_show_latency`.
4. Implement.
**Verify:** both branches green; no double marker.

### Task 3 — Plugin: register `async_edit` mode and make it the DEFAULT
**Files:** `constants.py:25` (+`"async_edit"`) and `constants.py:28` → `DEFAULT_STREAM_MODE = "async_edit"`; add `OUTCOME_ASYNC_EDITED`, `CORRECTION_MARKER`; `config.py` (default `stream_mode="async_edit"` in the dataclass/`from_ctx` fallback, add `correction_show_latency`, `async_edit_verifier_timeout_ms`, `async_edit_max_age_ms`); `plugin.yaml` (mode description + default + version bump).
**Steps (TDD):** a zero-config `ReflexionConfig` resolves `stream_mode == "async_edit"`; config accepts `async_edit`, rejects garbage; new config keys round-trip.

### Task 4 — Plugin: async_edit delivery path
**Objective:** In `on_transform_llm_output`, `stream_mode=="async_edit"` → return original text immediately, stash delivered `message_id` (from Task 1) + turn start time on `_TurnState`; defer to `on_post_llm_call` (clone the `:2024` async_audit branch).
**Steps (TDD):** test zero foreground verify + `message_id` captured + `delivered_at_ms` stored.

### Task 5 — Plugin: background patch worker
**Objective:** `on_post_llm_call` for `async_edit` submits a background job running `_run_verification_pipeline(force_reflection_only=False)`; on `patched_text`, call `apply_correction(ctx, message_id, patched_text, elapsed_ms)`.
**Steps (TDD):**
1. Fabricated reply → background yields patch → `apply_correction` edits (or posts) with `♻️ corrected in Nms`; outcome `patched`/`async_edited`.
2. Clean reply → no correction call; outcome `clean`.
3. Verifier/reflector timeout → no correction; outcome timeout.
4. Idempotency: edit once; honor `async_edit_max_age_ms` (skip stale).
**Verify:** live Telegram false-claim flips to corrected + marker a few seconds later.

### Task 6 — Plugin: `♻️ corrected` in `reconcile` (+ latency)
**Objective:** On reconcile patch (`runtime.py:2070`), append marker (+ `in {ms}ms` if flag) before returning `patched_text`; `ms` = foreground verify+reflect time. Idempotent.
**Steps (TDD):** patched → `patched_text + marker`; clean → unchanged; no double marker.

### Task 7 — Telemetry, stats, docs
Record `edited`/`posted`, edit latency, `async_edited` count in telemetry + `/hermes-reflexion-stats`; update `README.md` (mode table, marker, two-path, per-platform matrix, vendored patch), `CHANGELOG.md`, `plugin.yaml`.

### Task 8 — Suite + live reload
`cd ~/.hermes/plugins/hermes-reflexion && PYTHONPATH=$HOME/.hermes/hermes-agent ~/.hermes/cache/scratch/rfx-venv/bin/python -m pytest tests/ -q --tb=short -p no:warnings`; reload plugin; set `stream_mode=async_edit` (already the default), live false-claim test, confirm correction lands (`edited` on Telegram, `posted` on Signal); leave `stream_mode` at the default `async_edit`.

---

## Files likely to change
**Plugin:** `constants.py`, `config.py`, `runtime.py`, `reflector.py` (reuse patch path), new `messaging.py` (apply_correction), `plugin.yaml`, `README.md`, `CHANGELOG.md`, `docs/*`, `tests/*`.
**Vendored core patch:** `patches/0001-hermes-core-plugin-edit-message.patch`, `scripts/apply_core_patch.sh`.
**Core (patch target):** `gateway/stream_consumer.py`, `agent/stream_delivery.py`, `hermes_cli/plugins_context.py`, `gateway/plugin_messages.py`, `plugin_api.json`.

## Tests / validation
Unit: mode acceptance; async_edit return-original + zero foreground; background patch→edit; capability-present vs absent branch; per-platform fallback (edit vs post); marker + latency flag; idempotency + staleness; reconcile marker. Integration: live Telegram (edit) and a non-editable surface (new bubble). Regression: full suite green; `async_audit` unchanged; `reconcile` only gains the marker.

## Risks / tradeoffs / open questions
- **Vendored patch drift:** core patch may conflict on Hermes updates → keep it minimal, isolate in one `.patch`, re-verify with `git apply --check` after updates; the runtime `hasattr` probe means the plugin still works (new-bubble) if the patch is missing.
- **Edit window:** WhatsApp hard-caps edits at **15 min** (server-side); Telegram has no documented cap for bot edits (~48h "optimal" guidance). Corrections are **text-only**. Anything past the window, or a refused edit, falls back to a new bubble — expected. `async_edit_max_age_ms` guards staleness (set < 15 min).
- **Persisted marker:** `transform_llm_output` runs pre-persistence, so reconcile's `♻️ corrected` is stored in the reply — acceptable/desired; note it enters prompt history.
- **Latency semantics:** `async_edit` `ms` is wall-clock delivery→edit; may be seconds. Confirm Tom wants seconds shown as-is vs a coarse label.
- **Double correction:** a turn patched by reconcile then re-flagged async must not edit twice — per-turn `edited` flag.
- **Default on non-editable surfaces:** with `async_edit` as the out-of-the-box default, Signal/BlueBubbles/Photon users get every correction as a new bubble (no edit API) — expected, but confirm that UX is acceptable as the default. Consider an auto-effective mode: `async_edit` when the surface can edit, else degrade to a new bubble (already the fallback).

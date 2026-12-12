# Vendored Hermes Agent Core Patches

This directory contains **optional** core patches for [`NousResearch/hermes-agent`](https://github.com/NousResearch/hermes-agent) that unlock full native capabilities for `hermes-reflexion` while keeping upstream checkout changes small, auditable, and cleanly reversible.

> **Vanilla compatibility:** `hermes-reflexion` works out-of-the-box on an **unpatched** `hermes-agent` checkout. Without these patches, `async_edit` falls back to posting a concise decorated follow-up correction bubble (`✏️ Correction to my previous message: …`), and turn-start grounding uses inline user-message extraction (covering `@`-references, context warnings, quoted replies, inlined attachments, media notes, and `<memory-context>` blocks).

---

## Target Hermes Agent Version

| Field | Value |
| :--- | :--- |
| **Target repository** | `NousResearch/hermes-agent` (`main`, Manifest v2 plugin runtime, Python 3.11+) |
| **Tested base commit** | `d27f22d181` (`2026-12-07`) / `3efbd1e6a3` (`v2026.5.16-75801-g3efbd1e6a3`, derived version `0.14.0+`) |
| **Required core architecture** | `agent/turn_finalizer.py`, `agent/turn_stop_gates.py`, `gateway/stream_consumer*.py`, `gateway/plugin_messages.py`, `persistence/sqlite/conversation/_store/messages.py`, `session_rules/turns.py`, `hermes_cli/plugins_context.py` |
| **Patch order** | Strictly sequential: `0001` then `0002` (both touch `agent/codex_runtime.py` and `agent/turn_finalizer.py`) |
| **`plugins.isolation: host`** | Fully supported by both patches |

Always run `--check` before `--apply` when targeting a newer or older `hermes-agent` commit.

---

## Patch Catalog

### `0001-hermes-core-plugin-edit-message.patch` — Scoped In-Place Reply Editing & `state.db` Rewrite
Upgrades `async_edit` from post-delivery follow-up bubbles to **in-place multi-segment message editing** plus **marker-free SQLite transcript rewriting** so both the user's chat bubble and the agent's persisted history stay in sync.

- **In-place multi-segment reply editing (`PluginContext.edit_reply` / `gateway/plugin_messages.py`):**
  - Tracks chronological delivered segment message IDs across streamed (`GatewayStreamConsumer`), non-streamed (`_send_final_text`), and queued-first-response turns in bounded 32-turn `ConversationState.delivered_turn_replies` (cleared on `/new` and `/resume`).
  - Handles `1->1`, `1->N` continuation sends, `M->N`, and `M->1` (delete extra segments or `"♻️"` overwrite fallback), oversized-edit splitting (`SPLITS_OVERSIZED_FINAL_EDIT`), `.md` file-handoff (`sent_as_file`) and `partial_overflow` reconciliation, `💭 Reasoning` + `FooteredReply` preservation, and non-blocking in-flight delivery waits without self-stalling the event loop.
  - Enforces strict profile and session ownership and resolves `session_id -> session_key` for `plugins.isolation: host` subprocess RPCs.
- **Marker-free SQLite transcript rewriting (`PluginContext.update_assistant_message` / `hermes_state.py` / `persistence/`):**
  - Stamps `display_metadata["turn_id"]` on persisted assistant rows.
  - Rewrites the matching final assistant row in SQLite (`MessageRepository` / `SQLiteMessageRepository` / `_SessionDB`) with durable `reflexion_corrected` idempotency, compression-lineage tip + parent updates, cleared `api_content`/`codex_message_items`, same-transaction `_reconcile_display_orders`, recomputed `transcript_row_snapshot`, and cached `AIAgent._session_messages` sync.
  - Strips end-anchored (`\Z`) display-only `♻️ corrected[ in Nms]` markers via `session_rules/turns.py:strip_correction_marker` across write and read paths so the badge never leaks into stored transcripts or future prompt history.
- **Touched files (25):** `agent/{codex_runtime,session_persistence,turn_final_response,turn_finalizer}.py`, `gateway/{platforms/base,plugin_messages,run_notifications,run_turn,run_turn_final_reconcile,run_turn_persistence,run_turn_runner,session_state,session_transcript,stream_consumer,stream_consumer_ceiling,stream_consumer_fallback,stream_consumer_transport}.py`, `hermes_cli/{plugin_messages,plugins_context}.py`, `hermes_state.py`, `persistence/{conversation/messages,sqlite/conversation/messages,sqlite/conversation/_store/messages}.py`, `session_rules/turns.py`, `tests/gateway/test_plugin_edit_reply.py`.

### `0002-hermes-core-turn-grounding.patch` — Bounded Turn-Start Grounding Payload
Supplies an authoritative, secret-redacted `turn_grounding` list to plugin verification hooks so `hermes-reflexion` can verify factual claims on **zero-tool turns** (and combine turn-start context with live tool calls) **without** serializing `conversation_history` or `request_messages` across `plugins.isolation: host` IPC.

- **New extractor module (`agent/turn_grounding.py`):**
  - Extracts bounded (`<= 12` items, `<= 1,600` chars/item, `<= 12,000` total chars), force-redacted, sentinel-safe grounding items covering:
    1. Turn-scoped `@`-references (`@file`, `@folder`, `@url`, `@diff`, `@staged`, `@git`, plugin `@`-refs) and `--- Context Warnings ---`.
    2. Gateway inbound quoted replies (`[Replying to...]`, with display-only `♻️` badges stripped), inlined text documents (`[Content of <name>]:`), and vision/media attachment notes (`[The user sent ...]`, preserving `[...]` OCR tokens).
    3. External `MemoryProvider` / RAG prefetch (`ext_prefetch_cache` / `<memory-context>` blocks).
    4. Bounded recent prior-turn `role="tool"` outputs (`turn_offset in {-1, -2, -3}`), stopping cleanly at compaction summaries and skipping steer/scaffolding carriers.
  - Strips `@url:` userinfo/`?query`/`#fragment` on `ref` labels, strips circular `<reflexion-memory>` echoes, scrubs closed and unclosed PEM private keys, and fails open (`None`) on unexpected internal errors with zero logging.
- **Hook wiring (`agent/turn_context.py`, `agent/turn_stop_gates.py`, `agent/turn_finalizer.py`, `agent/codex_runtime.py`, `hermes_cli/plugins.py`):**
  - Delivers `turn_grounding` to `pre_verify` (alongside `turn_id`), `transform_llm_output`, and `post_llm_call` (including end-of-turn `post_llm_call` on `codex_app_server`).
  - Explicitly excludes static workspace/profile system-prompt files (`AGENTS.md`, `CLAUDE.md`, `MEMORY.md`, `USER.md`) and full `conversation_history`.
- **Touched files (7):** `agent/{codex_runtime,turn_context,turn_finalizer,turn_grounding,turn_stop_gates}.py`, `hermes_cli/plugins.py`, `tests/agent/test_turn_grounding.py`.

---

## Applying, Checking & Reverting

Use the bundled atomic multi-patch helper [`../scripts/apply_core_patch.sh`](../scripts/apply_core_patch.sh). It manages `0001` and `0002` together, supports seamless upgrades from a `0001`-only (`v0.2.0`) checkout, and leaves the target repository untouched if either patch conflicts:

```bash
# 1. Dry-run compatibility check against your hermes-agent checkout
../scripts/apply_core_patch.sh --check --hermes-dir ~/.hermes/hermes-agent

# 2. Apply patches 0001 and 0002 atomically (idempotent; upgrades 0001-only checkouts)
../scripts/apply_core_patch.sh --apply --hermes-dir ~/.hermes/hermes-agent

# 3. Revert both patches cleanly in reverse order (0002 then 0001) before upstream git pull/update
../scripts/apply_core_patch.sh --reverse --hermes-dir ~/.hermes/hermes-agent
```

### Verifying After Applying

From your patched `hermes-agent` checkout:

```bash
scripts/run_tests.sh \
  tests/gateway/test_plugin_edit_reply.py \
  tests/agent/test_turn_grounding.py \
  ~/.hermes/plugins/hermes-reflexion/tests -q
```

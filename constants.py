"""Tokenized defaults, caps, reason codes, KPI enums, and JSON schemas for ``hermes-reflexion``."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Final

# Plugin version & logger namespace
PLUGIN_VERSION: Final[str] = "0.2.0"
LOGGER_NAME: Final[str] = "hermes_reflexion"

# Registered Hermes auxiliary LLM task slots & asymmetric default reasoning efforts
AUX_TASK_VERIFIER: Final[str] = "reflexion_verifier"
AUX_TASK_REFLECTOR: Final[str] = "reflexion_reflector"
DEFAULT_VERIFIER_REASONING_EFFORT: Final[str] = "none"
DEFAULT_REFLECTOR_REASONING_EFFORT: Final[str] = "low"

# Static zero-PII audit purpose tokens passed to ctx.llm.complete_structured
PURPOSE_TIER2_VERIFY: Final[str] = "tier2_verify"
PURPOSE_REFLECT_PATCH: Final[str] = "reflect_patch"
PURPOSE_REFLECT_ONLY: Final[str] = "reflect_only"

# Execution / delivery modes & classic CLI patch styles
STREAM_MODES: Final[tuple[str, ...]] = ("reconcile", "hold", "observe_only", "async_audit", "async_edit")
CLI_PATCH_STYLES: Final[tuple[str, ...]] = ("replace", "append_note")

DEFAULT_STREAM_MODE: Final[str] = "async_edit"
DEFAULT_CLI_PATCH_STYLE: Final[str] = "replace"
DEFAULT_ENABLE_LLM_VERIFIER: Final[bool] = True
DEFAULT_ENABLE_IN_TURN_PRE_VERIFY: Final[bool] = True
DEFAULT_MAX_REFLEXION_ITERATIONS: Final[int] = 1
MIN_REFLEXION_ITERATIONS: Final[int] = 1
MAX_REFLEXION_ITERATIONS: Final[int] = 2
DEFAULT_MIN_TOOL_CALLS_FOR_LLM: Final[int] = 1
MIN_MIN_TOOL_CALLS_FOR_LLM: Final[int] = 0
MAX_MIN_TOOL_CALLS_FOR_LLM: Final[int] = 10
DEFAULT_VERIFY_TOOLLESS_TURNS: Final[bool] = False
DEFAULT_VERIFY_TURN_GROUNDING: Final[bool] = True
DEFAULT_PRIOR_TOOL_GROUNDING_TURNS: Final[int] = 2
MIN_PRIOR_TOOL_GROUNDING_TURNS: Final[int] = 0
MAX_PRIOR_TOOL_GROUNDING_TURNS: Final[int] = 3
DEFAULT_FLAG_CONFIDENCE_THRESHOLD: Final[float] = 0.75
MIN_FLAG_CONFIDENCE_THRESHOLD: Final[float] = 0.50
MAX_FLAG_CONFIDENCE_THRESHOLD: Final[float] = 0.99
MIN_MEMORY_WINDOW_OMEGA: Final[int] = 0
MIN_MEMORY_TTL_HOURS: Final[int] = 1
MAX_MEMORY_TTL_HOURS: Final[int] = 720
DEFAULT_CROSS_SESSION_MEMORY: Final[bool] = False
MIN_KPI_LOG_INTERVAL_TURNS: Final[int] = 0
MAX_KPI_LOG_INTERVAL_TURNS: Final[int] = 1000
MIN_ROLLING_WINDOW: Final[int] = 5
MAX_ROLLING_WINDOW: Final[int] = 500
DEFAULT_EVALUATE_SUBAGENTS: Final[bool] = False

# Host hook timeout defaults (matching hermes_cli.plugins_dispatch)
DEFAULT_HOOK_CALLBACK_TIMEOUT_SECONDS: Final[float] = 30.0
MAX_HOOK_CALLBACK_TIMEOUT_SECONDS: Final[float] = 600.0

# Single-bubble safe in-place edit character limits when gateway streaming is active (P0-5, P1-B)
SAFE_RECONCILE_EDIT_CHARS: dict[str, int] = {
    "discord": 1850,
    "slack": 3400,
    "google_chat": 3600,
    "dingtalk": 3600,
    "whatsapp": 3800,
    "matrix": 3800,
    "mattermost": 3800,
    "telegram": 3900,
}

# Operational wall-clock budgets, concurrency limits, and storage caps
DEFAULT_TOTAL_BUDGET_MS: Final[int] = 12000
MIN_TOTAL_BUDGET_MS: Final[int] = 1000
MAX_TOTAL_BUDGET_MS: Final[int] = 20000
MAX_ASYNC_TOTAL_BUDGET_MS: Final[int] = 24000

DEFAULT_VERIFIER_TIMEOUT_MS: Final[int] = 6000
DEFAULT_REFLECTOR_TIMEOUT_MS: Final[int] = 6500
DEFAULT_ASYNC_REFLECTOR_TIMEOUT_MS: Final[int] = 10000
MIN_STAGE_TIMEOUT_MS: Final[int] = 500
MAX_STAGE_TIMEOUT_MS: Final[int] = 15000

# Reasoning-model-safe auxiliary LLM max_tokens budgets
VERIFIER_MAX_TOKENS: Final[int] = 2048
REFLECT_ONLY_MAX_TOKENS: Final[int] = 1024
CLI_APPEND_NOTE_MAX_TOKENS: Final[int] = 1536
REFLECT_PATCH_MIN_MAX_TOKENS: Final[int] = 2048
REFLECT_PATCH_MAX_MAX_TOKENS: Final[int] = 6144
REFLECT_PATCH_HEADROOM_TOKENS: Final[int] = 1536

MIN_LLM_STAGE_BUDGET_MS: Final[int] = 1200
STAGE_DEADLINE_SAFETY_MARGIN_MS: Final[int] = 250

MAX_INFLIGHT_LLM_WORKERS: Final[int] = 4
MAX_INFLIGHT_TURNS: Final[int] = 256
TURN_STATE_TTL_SECONDS: Final[float] = 3600.0

CIRCUIT_BREAKER_STRIKE_THRESHOLD: Final[int] = 3
CIRCUIT_BREAKER_COOLDOWN_SECONDS: Final[float] = 60.0
CONFIG_CACHE_TTL_SECONDS: Final[float] = 2.0

MAX_EVIDENCE_ITEMS_PER_TURN: Final[int] = 24
MAX_TURN_GROUNDING_ITEMS: Final[int] = 12
MAX_GROUNDING_REF_CHARS: Final[int] = 80
MAX_EVIDENCE_EXCERPT_CHARS: Final[int] = 1600
MAX_TOTAL_EVIDENCE_PROMPT_CHARS: Final[int] = 12000
MAX_CLAIMS_EVALUATED: Final[int] = 8

TURN_GROUNDING_SOURCES: Final[frozenset[str]] = frozenset({
    "attached_context",
    "context_warning",
    "quoted_reply",
    "inlined_attachment",
    "media_note",
    "memory_prefetch",
    "prior_tool",
})
PRIMARY_TURN_GROUNDING_SOURCES: Final[frozenset[str]] = frozenset({
    "attached_context",
    "context_warning",
    "inlined_attachment",
})

PATCH_MIN_LENGTH_RATIO: Final[float] = 0.25
PATCH_MAX_LENGTH_RATIO: Final[float] = 2.5
PATCH_MAX_LENGTH_FLOOR_EXTRA_CHARS: Final[int] = 280
PATCH_CONTEXT_WARNING_MIN_FLOOR_CHARS: Final[int] = 40

DEFAULT_MEMORY_WINDOW_OMEGA: Final[int] = 3
MAX_MEMORY_WINDOW_OMEGA: Final[int] = 5
DEFAULT_MEMORY_TTL_HOURS: Final[int] = 72
MAX_REFLECTION_LESSON_CHARS: Final[int] = 280
MIN_REFLECTION_LESSON_CHARS: Final[int] = 20
MAX_MEMORY_INJECT_CHARS: Final[int] = 900
MAX_EPISODIC_FILE_BYTES: Final[int] = 65536
MAX_EPISODIC_BUCKETS: Final[int] = 128

MAX_TELEMETRY_BYTES: Final[int] = 5 * 1024 * 1024
MAX_SNAPSHOT_LATENCY_SAMPLES: Final[int] = 500
DEFAULT_KPI_LOG_INTERVAL_TURNS: Final[int] = 25
DEFAULT_ROLLING_WINDOW: Final[int] = 50

STORE_FILE_MODE: Final[int] = 0o600
STORE_DIR_MODE: Final[int] = 0o700
JSONL_TAIL_CHUNK_BYTES: Final[int] = 65536

# Closed 8-state KPI outcomes & partition tuples (Plan §6.1, P1-1, P1-D)
OUTCOME_SKIPPED: Final[str] = "skipped"
OUTCOME_CLEAN: Final[str] = "clean"
OUTCOME_VERIFIER_TIMEOUT: Final[str] = "verifier_timeout"
OUTCOME_VERIFIER_ERROR: Final[str] = "verifier_error"
OUTCOME_PATCHED: Final[str] = "patched"
OUTCOME_REFLECTED_ONLY: Final[str] = "reflected_only"
OUTCOME_REJECTED: Final[str] = "rejected"
OUTCOME_REFLECTOR_TIMEOUT: Final[str] = "reflector_timeout"
OUTCOME_REFLECTOR_ERROR: Final[str] = "reflector_error"

EVALUATED_OUTCOMES: Final[tuple[str, ...]] = (
    OUTCOME_CLEAN,
    OUTCOME_VERIFIER_TIMEOUT,
    OUTCOME_VERIFIER_ERROR,
    OUTCOME_PATCHED,
    OUTCOME_REFLECTED_ONLY,
    OUTCOME_REJECTED,
    OUTCOME_REFLECTOR_TIMEOUT,
    OUTCOME_REFLECTOR_ERROR,
)
FLAGGED_OUTCOMES: Final[tuple[str, ...]] = (
    OUTCOME_PATCHED,
    OUTCOME_REFLECTED_ONLY,
    OUTCOME_REJECTED,
    OUTCOME_REFLECTOR_TIMEOUT,
    OUTCOME_REFLECTOR_ERROR,
)
TIMEOUT_OUTCOMES: Final[tuple[str, ...]] = (
    OUTCOME_VERIFIER_TIMEOUT,
    OUTCOME_REFLECTOR_TIMEOUT,
)
ERROR_OUTCOMES: Final[tuple[str, ...]] = (
    OUTCOME_VERIFIER_ERROR,
    OUTCOME_REFLECTOR_ERROR,
)

# Tier-0 skip codes
SKIP_INTERNAL_FORK: Final[str] = "SKIP_INTERNAL_FORK"
SKIP_ABORTED_OR_EMPTY: Final[str] = "SKIP_ABORTED_OR_EMPTY"
SKIP_SILENCE_SENTINEL: Final[str] = "SKIP_SILENCE_SENTINEL"
SKIP_NO_GROUNDING_SURFACE: Final[str] = "SKIP_NO_GROUNDING_SURFACE"

# Tier-1 hard structural invariants & execution risk signals
T1_INVALID_REQUESTED_JSON: Final[str] = "T1_INVALID_REQUESTED_JSON"
T1_TRUNCATED_UNCLOSED_FENCE: Final[str] = "T1_TRUNCATED_UNCLOSED_FENCE"
T1_SIGNAL_UNRESOLVED_TOOL_ERROR: Final[str] = "T1_SIGNAL_UNRESOLVED_TOOL_ERROR"
T1_SIGNAL_FAILED_TEST_RUN: Final[str] = "T1_SIGNAL_FAILED_TEST_RUN"

# Tier-2 semantic grounding violation codes
EVIDENCE_CONTRADICTION: Final[str] = "EVIDENCE_CONTRADICTION"
UNSUPPORTED_FABRICATION: Final[str] = "UNSUPPORTED_FABRICATION"

# --- async_edit correction surfacing ---
# Auto-edit / follow-up fires ONLY on hard contradictions, never soft fabrications (decision 20261209.07).
HARD_CONTRADICTION_CODES: Final[frozenset[str]] = frozenset({EVIDENCE_CONTRADICTION})
CORRECTION_MARKER: Final[str] = "♻️ corrected"
DEFAULT_CORRECTION_SHOW_LATENCY: Final[bool] = True
DEFAULT_CORRECTION_FOLLOWUP_TEMPLATE: Final[str] = "✏️ Correction to my previous message:\n\n{body}"
# Delay before posting the follow-up so the original reply finishes delivering first (ordering).
DEFAULT_CORRECTION_FOLLOWUP_DELAY_MS: Final[int] = 2000
MIN_CORRECTION_FOLLOWUP_DELAY_MS: Final[int] = 0
MAX_CORRECTION_FOLLOWUP_DELAY_MS: Final[int] = 30000
# Scope of the follow-up correction: "minimal" = only the changed sentence(s) (diff of original
# vs validated patch); "full" = the whole corrected response.
CORRECTION_SCOPES: Final[tuple[str, ...]] = ("minimal", "full")
DEFAULT_CORRECTION_SCOPE: Final[str] = "minimal"
# Max characters for the standalone correction note (the model's minimal fix); longer is truncated.
CORRECTION_NOTE_MAX_CHARS: Final[int] = 400
DEFAULT_ASYNC_EDIT_MAX_AGE_MS: Final[int] = 45000
MIN_ASYNC_EDIT_MAX_AGE_MS: Final[int] = 1000
MAX_ASYNC_EDIT_MAX_AGE_MS: Final[int] = 840000
# Platforms with no user-facing delivery channel: never post a correction follow-up.
NON_DELIVERABLE_PLATFORMS: Final[frozenset[str]] = frozenset({"cron", "api_server", "subagent", "headless"})
OMITTED_TOOL_FAILURE: Final[str] = "OMITTED_TOOL_FAILURE"
OMITTED_PROMPT_CONSTRAINT: Final[str] = "OMITTED_PROMPT_CONSTRAINT"

# Remediation, surface-safety, and operational reason codes
SPLIT_EDIT_GUARD: Final[str] = "SPLIT_EDIT_GUARD"
PRE_VERIFY_RETRY_RESOLVED: Final[str] = "PRE_VERIFY_RETRY_RESOLVED"
STREAM_MODE_RELOAD_REQUIRED: Final[str] = "STREAM_MODE_RELOAD_REQUIRED"
ASYNC_EDIT_IN_PLACE: Final[str] = "ASYNC_EDIT_IN_PLACE"
ASYNC_EDIT_PERSISTED: Final[str] = "ASYNC_EDIT_PERSISTED"
ASYNC_EDIT_ALREADY_CORRECTED: Final[str] = "ASYNC_EDIT_ALREADY_CORRECTED"
ASYNC_FOLLOWUP_POST_DELIVERY: Final[str] = "ASYNC_FOLLOWUP_POST_DELIVERY"
ASYNC_FOLLOWUP_DIRECT: Final[str] = "ASYNC_FOLLOWUP_DIRECT"
ASYNC_FOLLOWUP_SOFT_ONLY: Final[str] = "ASYNC_FOLLOWUP_SOFT_ONLY"
ASYNC_FOLLOWUP_NON_DELIVERABLE: Final[str] = "ASYNC_FOLLOWUP_NON_DELIVERABLE"
ASYNC_FOLLOWUP_UNAVAILABLE: Final[str] = "ASYNC_FOLLOWUP_UNAVAILABLE"
ASYNC_FOLLOWUP_STALE: Final[str] = "ASYNC_FOLLOWUP_STALE"
ASYNC_FOLLOWUP_EMPTY: Final[str] = "ASYNC_FOLLOWUP_EMPTY"
ASYNC_FOLLOWUP_SEND_FAILED: Final[str] = "ASYNC_FOLLOWUP_SEND_FAILED"
ASYNC_EDIT_HOST_ISOLATION_UNSUPPORTED: Final[str] = "ASYNC_EDIT_HOST_ISOLATION_UNSUPPORTED"

# Monotonic Re-Verification Gate rejection codes
GATE_EMPTY_PATCH: Final[str] = "GATE_EMPTY_PATCH"
GATE_SILENCE_PATCH: Final[str] = "GATE_SILENCE_PATCH"
GATE_HARD_INVARIANT_FAILED: Final[str] = "GATE_HARD_INVARIANT_FAILED"
GATE_LENGTH_DRIFT: Final[str] = "GATE_LENGTH_DRIFT"

# Closed zero-PII diagnostic error & timeout sub-codes
ERR_LLM_EMPTY_OUTPUT: Final[str] = "ERR_LLM_EMPTY_OUTPUT"
ERR_LLM_THINK_TRUNCATED: Final[str] = "ERR_LLM_THINK_TRUNCATED"
ERR_LLM_JSON_TRUNCATED: Final[str] = "ERR_LLM_JSON_TRUNCATED"
ERR_LLM_JSON_INVALID: Final[str] = "ERR_LLM_JSON_INVALID"
ERR_LLM_NON_OBJECT_JSON: Final[str] = "ERR_LLM_NON_OBJECT_JSON"
ERR_LLM_SCHEMA_INVALID: Final[str] = "ERR_LLM_SCHEMA_INVALID"
ERR_LLM_UNAVAILABLE: Final[str] = "ERR_LLM_UNAVAILABLE"
ERR_LLM_PROVIDER_ERROR: Final[str] = "ERR_LLM_PROVIDER_ERROR"
ERR_LLM_DEADLINE_TIMEOUT: Final[str] = "ERR_LLM_DEADLINE_TIMEOUT"
ERR_LLM_BUDGET_EXHAUSTED: Final[str] = "ERR_LLM_BUDGET_EXHAUSTED"
ERR_LLM_CIRCUIT_OPEN: Final[str] = "ERR_LLM_CIRCUIT_OPEN"

# Gateway silence sentinels, POSIX negative-probe commands, test runners, and reserved filenames
LIVE_GATEWAY_SILENT_MARKERS: Final[frozenset[str]] = frozenset({
    "[SILENT]",
    "SILENT",
    "NO_REPLY",
    "NO REPLY",
    "[静默]",
    "静默",
    "[沉默]",
    "沉默",
    "[审核]",
    "审核",
})

BENIGN_EXIT1_COMMANDS: Final[frozenset[str]] = frozenset({
    "grep",
    "rg",
    "egrep",
    "fgrep",
    "diff",
    "cmp",
    "test",
    "[",
    "which",
    "lsof",
    "pgrep",
})

TEST_RUNNER_PREFIXES: Final[tuple[str, ...]] = (
    "pytest",
    "python -m pytest",
    "python3 -m pytest",
    "cargo test",
    "npm test",
    "pnpm test",
    "yarn test",
    "go test",
    "ruff",
    "mypy",
    "tsc",
    "scripts/run_tests.sh",
)

RESERVED_DATA_FILENAMES: Final[frozenset[str]] = frozenset({
    "episodic_memory.json",
    "telemetry.jsonl",
    "telemetry.jsonl.1",
    "kpi_snapshot.json",
    "state.json",
})

# Cross-provider portable JSON Schemas for ctx.llm.complete_structured
# (OpenAI json_schema, Anthropic output_config.format.json_schema, Gemini response_schema,
# OpenRouter, and jsonschema.validate: additionalProperties=False on every object,
# zero minimum/maximum bounds, and zero union type arrays.)
VERIFIER_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "flagged": {
            "type": "boolean",
            "description": (
                "True iff at least one evidence-bound claim violates the Evidence Ledger "
                "or explicit prompt constraint at or above the confidence threshold."
            ),
        },
        "issues": {
            "type": "array",
            "description": "Empty array [] when flagged is false; otherwise 1..4 grounded violations.",
            "items": {
                "type": "object",
                "properties": {
                    "code": {
                        "type": "string",
                        "description": (
                            "Violation code: EVIDENCE_CONTRADICTION, UNSUPPORTED_FABRICATION, "
                            "OMITTED_TOOL_FAILURE, or OMITTED_PROMPT_CONSTRAINT."
                        ),
                    },
                    "confidence": {
                        "type": "number",
                        "description": "Confidence score between 0.0 and 1.0.",
                    },
                    "evidence_ref": {
                        "type": "string",
                        "description": "Concise ledger reference (e.g. 'call#2:terminal') or empty string.",
                    },
                    "fix_directive": {
                        "type": "string",
                        "description": (
                            "Concise factual correction grounded strictly in the Evidence Ledger."
                        ),
                    },
                },
                "required": ["code", "confidence", "evidence_ref", "fix_directive"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["flagged", "issues"],
    "additionalProperties": False,
}

REFLECTOR_PATCH_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "reflection_lesson": {
            "type": "string",
            "description": (
                "Concise zero-PII operational reminder (<= 280 chars) capturing the grounding "
                "failure mode to avoid on subsequent turns."
            ),
        },
        "patched_response": {
            "type": "string",
            "description": (
                "Grounded replacement assistant response strictly entailed by the Evidence Ledger, "
                "preserving redaction sentinels and disclosing unresolved tool failures honestly."
            ),
        },
        "corrections": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "One short factual sentence strictly per EVIDENCE_CONTRADICTION issue in "
                "<flagged_issues> (same count and order as EVIDENCE_CONTRADICTION items only; "
                "empty array [] when no EVIDENCE_CONTRADICTION issue was flagged), each stating "
                "ONLY the corrected fact without re-explaining or restating the rest of the answer."
            ),
        },
    },
    "required": ["reflection_lesson", "patched_response", "corrections"],
    "additionalProperties": False,
}

REFLECTOR_ONLY_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "reflection_lesson": {
            "type": "string",
            "description": (
                "Concise zero-PII operational reminder (<= 280 chars) capturing the grounding "
                "failure mode to avoid on subsequent turns."
            ),
        },
    },
    "required": ["reflection_lesson"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class BoundedLlmResponse:
    """Result envelope returned by ``runtime._call_llm_bounded``."""

    ok: bool
    parsed: dict[str, Any] | None = None
    raw_text: str = ""
    timed_out: bool = False
    error_type: str | None = None
    duration_ms: float = 0.0
    total_tokens: int = 0
    error_code: str | None = None


_UNAVAILABLE_LLM_EXC_NAMES: Final[frozenset[str]] = frozenset({
    "PluginLlmTrustError",
    "AuxiliaryClientUnavailable",
    "PluginHostUnavailable",
    "PluginHostUnsupported",
})


def dedupe_codes(*groups: Iterable[str]) -> tuple[str, ...]:
    """Preserve first-seen order across one or more iterables of non-empty reason codes."""
    seen: set[str] = set()
    ordered: list[str] = []
    for group in groups:
        for code in group:
            if code and code not in seen:
                seen.add(code)
                ordered.append(code)
    return tuple(ordered)


def is_llm_timeout_exception(exc: BaseException) -> bool:
    """Return True when ``exc`` represents a local or bridged IPC timeout."""
    if isinstance(exc, TimeoutError):
        return True
    if "timeout" in type(exc).__name__.lower():
        return True
    return "timeout" in str(getattr(exc, "type_name", "")).lower()


def is_llm_unavailable_exception(exc: BaseException) -> bool:
    """Return True when ``exc`` indicates an untrusted or unconfigured auxiliary LLM bridge."""
    exc_name = type(exc).__name__
    if exc_name in _UNAVAILABLE_LLM_EXC_NAMES:
        return True
    remote_type = str(getattr(exc, "type_name", "") or "").strip()
    if remote_type in _UNAVAILABLE_LLM_EXC_NAMES:
        return True
    return isinstance(exc, PermissionError) and str(exc).startswith("PluginLlmTrustError:")


def classify_llm_exception(exc: BaseException, *, duration_ms: float = 0.0) -> BoundedLlmResponse:
    """Classify an auxiliary LLM exception into a zero-PII ``BoundedLlmResponse``."""
    timed_out = is_llm_timeout_exception(exc)
    if timed_out:
        err_code = ERR_LLM_DEADLINE_TIMEOUT
    elif is_llm_unavailable_exception(exc):
        err_code = ERR_LLM_UNAVAILABLE
    else:
        err_code = ERR_LLM_PROVIDER_ERROR
    return BoundedLlmResponse(
        ok=False,
        parsed=None,
        timed_out=timed_out,
        error_type=type(exc).__name__,
        duration_ms=duration_ms,
        total_tokens=0,
        error_code=err_code,
    )

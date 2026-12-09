"""Profile-safe, thread-safe Reflexion runtime coordinator for ``hermes-reflexion``.

Wires the two-tier Generic Grounding Verifier (``M_e``), Self-Reflection & Monotonic
Re-Verification Patcher (``M_sr``), session-scoped Episodic Verbal Memory (``mem``),
and closed 8-state KPI & iteration latency telemetry onto Hermes's 8 lifecycle hooks:

  - Dynamic ``Path(self.ctx.state.data_dir)`` resolution on every call (never cached at
    ``register()`` time) so multiplexed multi-profile gateways stay strictly isolated.
  - 2.0s ``ProfileConfigCache`` snapshotted onto ``_TurnState`` at ``on_pre_llm_call`` so
    ``on_post_tool_call`` and ``on_post_api_request`` issue zero ``ctx.get_config`` RPCs.
  - Plugin-owned bounded wall-clock LLM waiter (``_call_llm_bounded``) with non-blocking
    ``BoundedSemaphore(4)`` and 3-strike consecutive-timeout circuit breaker (``P0-1``).
  - Narrow hook callback signatures (zero ``**kwargs``, zero ``conversation_history``)
    for minimal JSON-RPC serialization under ``plugins.isolation: host`` (``P1-5``).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import difflib
import inspect
import json
import logging
import math
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

try:
    from .config import CachedProfileConfig, ProfileConfigCache, ReflexionConfig
    from .constants import (
        AUX_TASK_REFLECTOR,
        AUX_TASK_VERIFIER,
        CIRCUIT_BREAKER_COOLDOWN_SECONDS,
        CIRCUIT_BREAKER_STRIKE_THRESHOLD,
        CONFIG_CACHE_TTL_SECONDS,
        CORRECTION_MARKER,
        CORRECTION_NOTE_MAX_CHARS,
        HARD_CONTRADICTION_CODES,
        NON_DELIVERABLE_PLATFORMS,
        ERR_LLM_BUDGET_EXHAUSTED,
        ERR_LLM_CIRCUIT_OPEN,
        ERR_LLM_DEADLINE_TIMEOUT,
        ERR_LLM_EMPTY_OUTPUT,
        ERR_LLM_JSON_INVALID,
        ERR_LLM_JSON_TRUNCATED,
        ERR_LLM_NON_OBJECT_JSON,
        ERR_LLM_PROVIDER_ERROR,
        ERR_LLM_SCHEMA_INVALID,
        ERR_LLM_THINK_TRUNCATED,
        ERR_LLM_UNAVAILABLE,
        LOGGER_NAME,
        MAX_INFLIGHT_LLM_WORKERS,
        MAX_INFLIGHT_TURNS,
        OUTCOME_CLEAN,
        OUTCOME_PATCHED,
        OUTCOME_SKIPPED,
        OUTCOME_VERIFIER_ERROR,
        OUTCOME_VERIFIER_TIMEOUT,
        PLUGIN_VERSION,
        PRE_VERIFY_RETRY_RESOLVED,
        SAFE_RECONCILE_EDIT_CHARS,
        SKIP_ABORTED_OR_EMPTY,
        SKIP_INTERNAL_FORK,
        SKIP_NO_GROUNDING_SURFACE,
        SPLIT_EDIT_GUARD,
        STREAM_MODE_RELOAD_REQUIRED,
        TURN_STATE_TTL_SECONDS,
        BoundedLlmResponse,
    )
    from .episodic_memory import EpisodicMemoryStore
    from .evidence import (
        EvidenceLedger,
        PromptConstraints,
        bridge_redact,
        normalize_user_message,
    )
    from .reflector import build_pre_verify_nudge, run_reflector_and_gate
    from .telemetry import TelemetryManager, TurnSettlement, hash_turn_ref
    from .verifier import (
        evaluate_tier0,
        evaluate_tier1,
        fail_open_return,
        run_tier2_verifier,
        strip_reflexion_echo_tags,
    )
except ImportError:
    from config import (  # type: ignore[no-redef]
        CachedProfileConfig,
        ProfileConfigCache,
        ReflexionConfig,
    )
    from constants import (  # type: ignore[no-redef]
        AUX_TASK_REFLECTOR,
        AUX_TASK_VERIFIER,
        CIRCUIT_BREAKER_COOLDOWN_SECONDS,
        CIRCUIT_BREAKER_STRIKE_THRESHOLD,
        CONFIG_CACHE_TTL_SECONDS,
        CORRECTION_MARKER,
        CORRECTION_NOTE_MAX_CHARS,
        HARD_CONTRADICTION_CODES,
        NON_DELIVERABLE_PLATFORMS,
        ERR_LLM_BUDGET_EXHAUSTED,
        ERR_LLM_CIRCUIT_OPEN,
        ERR_LLM_DEADLINE_TIMEOUT,
        ERR_LLM_EMPTY_OUTPUT,
        ERR_LLM_JSON_INVALID,
        ERR_LLM_JSON_TRUNCATED,
        ERR_LLM_NON_OBJECT_JSON,
        ERR_LLM_PROVIDER_ERROR,
        ERR_LLM_SCHEMA_INVALID,
        ERR_LLM_THINK_TRUNCATED,
        ERR_LLM_UNAVAILABLE,
        LOGGER_NAME,
        MAX_INFLIGHT_LLM_WORKERS,
        MAX_INFLIGHT_TURNS,
        OUTCOME_CLEAN,
        OUTCOME_PATCHED,
        OUTCOME_SKIPPED,
        OUTCOME_VERIFIER_ERROR,
        OUTCOME_VERIFIER_TIMEOUT,
        PLUGIN_VERSION,
        PRE_VERIFY_RETRY_RESOLVED,
        SAFE_RECONCILE_EDIT_CHARS,
        SKIP_ABORTED_OR_EMPTY,
        SKIP_INTERNAL_FORK,
        SKIP_NO_GROUNDING_SURFACE,
        SPLIT_EDIT_GUARD,
        STREAM_MODE_RELOAD_REQUIRED,
        TURN_STATE_TTL_SECONDS,
        BoundedLlmResponse,
    )
    from episodic_memory import EpisodicMemoryStore  # type: ignore[no-redef]
    from evidence import (  # type: ignore[no-redef]
        EvidenceLedger,
        PromptConstraints,
        bridge_redact,
        normalize_user_message,
    )
    from reflector import (  # type: ignore[no-redef]
        build_pre_verify_nudge,
        run_reflector_and_gate,
    )
    from telemetry import (  # type: ignore[no-redef]
        TelemetryManager,
        TurnSettlement,
        hash_turn_ref,
    )
    from verifier import (  # type: ignore[no-redef]
        evaluate_tier0,
        evaluate_tier1,
        fail_open_return,
        run_tier2_verifier,
        strip_reflexion_echo_tags,
    )

# Allowlisted public Hermes helper in plugin_api.json (gateway.session_context:get_session_env)
try:
    from gateway.session_context import get_session_env as _gw_get_session_env
except Exception:  # pragma: no cover - standalone execution outside Hermes environment
    _gw_get_session_env = None  # type: ignore[assignment]

__all__ = ["ReflexionRuntime", "call_with_supported_kwargs"]

# Tokenized runtime operational limits & static telemetry codes
ASYNC_AUDIT_MAX_WORKERS: Final[int] = 2
ASYNC_AUDIT_MAX_PENDING: Final[int] = 32
ASYNC_AUDIT_FINALIZE_CAP_MS: Final[int] = 5000
MAX_CACHED_TELEMETRY_SCOPES: Final[int] = 64
MAX_JSON_SCAN_OFFSETS: Final[int] = 32
MIN_DIRECT_WAIT_TIMEOUT_S: Final[float] = 0.05
POST_DELIVERY_WAIT_S: Final[float] = 15.0
CIRCUIT_OPEN_CODE: Final[str] = "LLM_TIMEOUT_CIRCUIT_OPEN"
SKIP_ASYNC_QUEUE_SATURATED: Final[str] = "SKIP_ASYNC_QUEUE_SATURATED"
SINGLE_QUERY_ENV_VAR: Final[str] = "HERMES_SINGLE_QUERY_SESSION"
EPISODIC_MEMORY_FILENAME: Final[str] = "episodic_memory.json"
_FALSY_STRINGS: Final[frozenset[str]] = frozenset({"0", "false", "no", "off"})
_UNAVAILABLE_EXC_NAMES: Final[frozenset[str]] = frozenset({
    "PluginLlmTrustError",
    "AuxiliaryClientUnavailable",
    "PluginHostUnavailable",
    "PluginHostUnsupported",
})
_UNEXPECTED_KWARG_RE: Final[re.Pattern[str]] = re.compile(
    r"unexpected keyword argument\s+['\"`]([A-Za-z_][A-Za-z0-9_]*)['\"`]"
)
_JSON_FENCE_RE: Final[re.Pattern[str]] = re.compile(
    r"```(?:json)?\s*(.*?)```",
    re.DOTALL | re.IGNORECASE,
)
_THINK_OPEN_AT_POS_RE: Final[re.Pattern[str]] = re.compile(
    r"<(think(?:ing)?)(?=$|[\s>/])[^>]*>?",
    re.IGNORECASE,
)
_THINK_CLOSE_TAG_RE_BY_NAME: Final[dict[str, re.Pattern[str]]] = {
    "think": re.compile(r"</think\s*>", re.IGNORECASE),
    "thinking": re.compile(r"</thinking\s*>", re.IGNORECASE),
}


def call_with_supported_kwargs(
    target_fn: Callable[..., Any],
    invoke_fn: Callable[..., Any],
    *,
    optional_kwargs: Mapping[str, Any] | None = None,
) -> tuple[Any, frozenset[str]]:
    """Invoke ``invoke_fn(**accepted_optional_kwargs)`` across Hermes ``PluginContext`` versions.

    Negotiates optional newer keyword arguments in two stages:
      1. ``inspect.signature(target_fn)`` pre-filtering when ``target_fn`` exposes an explicit
         parameter list without ``**kwargs`` (zero exception overhead on in-process ``PluginContext``).
      2. Iterative ``(TypeError, RuntimeError)`` retry stripping rejected optional keyword arguments
         when ``target_fn`` is a ``(*args, **kwargs)`` proxy (such as ``RemotePluginContext``'s
         ``functools.partial`` bridge raising ``TypeError`` or ``PluginHostError``) or an opaque
         callable. Unrelated ``TypeError``/``RuntimeError`` exceptions inside the callee propagate.
    """
    opt = dict(optional_kwargs) if optional_kwargs else {}
    if not opt:
        return invoke_fn(), frozenset()

    try:
        params = inspect.signature(target_fn).parameters
    except (TypeError, ValueError):
        active_opt = dict(opt)
    else:
        if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            active_opt = dict(opt)
        else:
            accepted_names = {
                name
                for name, param in params.items()
                if param.kind
                in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
            }
            active_opt = {k: v for k, v in opt.items() if k in accepted_names}

    max_retries = len(active_opt)
    for _ in range(max_retries + 1):
        try:
            return invoke_fn(**active_opt), frozenset(active_opt)
        except (TypeError, RuntimeError) as exc:
            if not active_opt:
                raise
            msg = str(exc)
            if "unexpected keyword argument" not in msg:
                raise
            match = _UNEXPECTED_KWARG_RE.search(msg)
            if match is not None:
                bad_key = match.group(1)
                if bad_key not in active_opt:
                    raise
                active_opt.pop(bad_key, None)
                continue
            mentioned = [k for k in active_opt if k in msg]
            if mentioned:
                for k in mentioned:
                    active_opt.pop(k, None)
            else:
                active_opt.pop(next(reversed(active_opt)), None)

    return invoke_fn(), frozenset()


def _scope_key(data_dir: Path) -> str:
    return str(Path(data_dir).resolve(strict=False))


def _safe_nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _is_llm_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if "timeout" in type(exc).__name__.lower():
        return True
    return "timeout" in str(getattr(exc, "type_name", "")).lower()


def _is_llm_unavailable_exception(exc: BaseException) -> bool:
    exc_name = type(exc).__name__
    if exc_name in _UNAVAILABLE_EXC_NAMES:
        return True
    remote_type = str(getattr(exc, "type_name", "") or "").strip()
    if remote_type in _UNAVAILABLE_EXC_NAMES:
        return True
    return isinstance(exc, PermissionError) and str(exc).startswith("PluginLlmTrustError:")


def _extract_llm_total_tokens(result: Any) -> int:
    usage = result.get("usage") if isinstance(result, Mapping) else getattr(result, "usage", None)
    if isinstance(usage, Mapping):
        total = _safe_nonneg_int(usage.get("total_tokens"))
        if total > 0:
            return total
        return _safe_nonneg_int(usage.get("input_tokens")) + _safe_nonneg_int(usage.get("output_tokens"))
    if usage is not None:
        total = _safe_nonneg_int(getattr(usage, "total_tokens", 0))
        if total > 0:
            return total
        return _safe_nonneg_int(getattr(usage, "input_tokens", 0)) + _safe_nonneg_int(
            getattr(usage, "output_tokens", 0)
        )
    if isinstance(result, Mapping):
        return _safe_nonneg_int(result.get("total_tokens"))
    return _safe_nonneg_int(getattr(result, "total_tokens", 0))


def _normalize_structured_payload(payload: Any, schema_name: str) -> dict[str, Any] | None:
    """Validate and normalize a candidate structured dict against ``schema_name`` semantics."""
    if not isinstance(payload, Mapping):
        return None
    d = dict(payload)

    if schema_name == "reflexion.verifier":
        if "flagged" not in d:
            return None
        raw_flagged = d.get("flagged")
        if isinstance(raw_flagged, bool):
            flagged = raw_flagged
        elif isinstance(raw_flagged, str):
            tok = raw_flagged.strip().lower()
            if tok == "true":
                flagged = True
            elif tok == "false":
                flagged = False
            else:
                return None
        else:
            return None

        raw_issues = d.get("issues")
        if raw_issues is None:
            issues_list: list[dict[str, Any]] = []
        elif isinstance(raw_issues, list):
            issues_list = []
            for item in raw_issues:
                if not isinstance(item, Mapping):
                    return None
                if item.get("code") is not None and not isinstance(item.get("code"), str):
                    return None
                if item.get("evidence_ref") is not None and not isinstance(item.get("evidence_ref"), str):
                    return None
                if item.get("fix_directive") is not None and not isinstance(item.get("fix_directive"), str):
                    return None
                raw_conf = item.get("confidence")
                if raw_conf is not None:
                    if isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float, str)):
                        return None
                    try:
                        conf_val = float(raw_conf)
                    except (TypeError, ValueError):
                        return None
                    if not math.isfinite(conf_val):
                        return None
                issues_list.append(dict(item))
        else:
            return None

        for legacy_key in ("claims", "violations", "findings"):
            legacy_entries = d.get(legacy_key)
            if legacy_entries is not None:
                if not isinstance(legacy_entries, list):
                    return None
                for entry in legacy_entries:
                    if not isinstance(entry, Mapping):
                        return None
                    if entry.get("code") is not None and not isinstance(entry.get("code"), str):
                        return None
                    if entry.get("verdict") is not None and not isinstance(entry.get("verdict"), str):
                        return None

        d["flagged"] = flagged
        d["issues"] = issues_list
        return d

    if schema_name == "reflexion.reflect_patch":
        raw_patch = d.get("patched_response")
        if not isinstance(raw_patch, str):
            return None
        raw_lesson = d.get("reflection_lesson")
        if raw_lesson is None:
            d["reflection_lesson"] = ""
        elif isinstance(raw_lesson, str):
            d["reflection_lesson"] = raw_lesson
        else:
            return None
        return d

    if schema_name == "reflexion.reflect_only":
        raw_lesson = d.get("reflection_lesson")
        if not isinstance(raw_lesson, str) or not raw_lesson.strip():
            return None
        return d

    return d


def _strip_think_outside_json_strings(raw_text: str) -> tuple[str, bool]:
    """Strip closed ``<think>...</think>`` blocks outside JSON strings and stop at unclosed ``<think``.

    Preserves literal ``<think`` / ``</think>`` substrings inside RFC 8259 double-quoted JSON
    string values while guaranteeing scratchpad text inside an unclosed ``<think>`` block is
    discarded and flagged via ``has_unclosed_think = True``.
    """
    out: list[str] = []
    n = len(raw_text)
    i = 0
    container_depth = 0
    in_json_string = False
    has_unclosed_think = False

    while i < n:
        ch = raw_text[i]
        if in_json_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(raw_text[i + 1])
                i += 2
                continue
            if ch == '"' or ch in ("\n", "\r"):
                in_json_string = False
            i += 1
            continue

        if ch == "<":
            open_match = _THINK_OPEN_AT_POS_RE.match(raw_text, i)
            if open_match is not None:
                open_tok = open_match.group(0)
                if open_tok.endswith("/>"):
                    i = open_match.end()
                    continue
                if not open_tok.endswith(">"):
                    has_unclosed_think = True
                    break
                tag_key = open_match.group(1).lower()
                close_match = _THINK_CLOSE_TAG_RE_BY_NAME[tag_key].search(raw_text, open_match.end())
                if close_match is None:
                    has_unclosed_think = True
                    break
                if out and not out[-1].isspace():
                    out.append("\n")
                i = close_match.end()
                continue

        if ch in ("{", "["):
            container_depth += 1
        elif ch in ("}", "]") and container_depth > 0:
            container_depth -= 1
        elif ch == '"' and container_depth > 0:
            in_json_string = True

        out.append(ch)
        i += 1

    return "".join(out), has_unclosed_think


def _recover_or_classify_structured_output(
    raw_result: Any,
    *,
    schema_name: str,
) -> tuple[dict[str, Any] | None, str, str | None]:
    """Recover ``<think>``-wrapped or fenced JSON for ``schema_name``, or return a closed error code."""
    if raw_result is None:
        return None, "", ERR_LLM_EMPTY_OUTPUT

    if isinstance(raw_result, Mapping):
        if "parsed" not in raw_result and "text" not in raw_result:
            norm = _normalize_structured_payload(raw_result, schema_name)
            if norm is not None:
                return norm, "", None
            return None, "", ERR_LLM_NON_OBJECT_JSON
        raw_text = str(raw_result.get("text") or "")
        pre_parsed = raw_result.get("parsed")
    else:
        raw_text = str(getattr(raw_result, "text", "") or "")
        pre_parsed = getattr(raw_result, "parsed", None)

    if not raw_text.strip():
        if pre_parsed is not None:
            norm = _normalize_structured_payload(pre_parsed, schema_name)
            if norm is not None:
                return norm, raw_text, None
            return None, raw_text, ERR_LLM_NON_OBJECT_JSON
        return None, raw_text, ERR_LLM_EMPTY_OUTPUT

    scan_target, has_unclosed_think = _strip_think_outside_json_strings(raw_text)
    had_outer_think = has_unclosed_think or (scan_target != raw_text)
    if pre_parsed is not None and not had_outer_think:
        norm = _normalize_structured_payload(pre_parsed, schema_name)
        if norm is not None:
            return norm, raw_text, None

    scan_stripped = scan_target.strip()
    if not scan_stripped:
        return (
            None,
            raw_text,
            ERR_LLM_THINK_TRUNCATED if has_unclosed_think else ERR_LLM_EMPTY_OUTPUT,
        )

    saw_valid_json = (pre_parsed is not None) and not had_outer_think

    # (a) Direct JSON parse of cleaned reply
    try:
        loaded = json.loads(scan_stripped)
    except ValueError:
        pass
    else:
        saw_valid_json = True
        norm = _normalize_structured_payload(loaded, schema_name)
        if norm is not None:
            return norm, raw_text, None
        if not has_unclosed_think:
            return None, raw_text, ERR_LLM_NON_OBJECT_JSON

    # (b) Fenced ```json ... ``` blocks in reverse order (preferring final conclusion block)
    for block in reversed(_JSON_FENCE_RE.findall(scan_target)):
        candidate = block.strip()
        if not candidate:
            continue
        try:
            loaded = json.loads(candidate)
        except ValueError:
            continue
        saw_valid_json = True
        norm = _normalize_structured_payload(loaded, schema_name)
        if norm is not None:
            return norm, raw_text, None

    # (c) Balanced JSONDecoder.raw_decode across up to 32 '{' offsets (preferring schema_name match)
    decoder = json.JSONDecoder()
    search_pos = 0
    scanned = 0
    while scanned < MAX_JSON_SCAN_OFFSETS:
        brace_idx = scan_target.find("{", search_pos)
        if brace_idx == -1:
            break
        search_pos = brace_idx + 1
        scanned += 1
        try:
            loaded, _end = decoder.raw_decode(scan_target, brace_idx)
        except ValueError:
            continue
        saw_valid_json = True
        norm = _normalize_structured_payload(loaded, schema_name)
        if norm is not None:
            return norm, raw_text, None

    if has_unclosed_think:
        return None, raw_text, ERR_LLM_THINK_TRUNCATED
    if saw_valid_json:
        return None, raw_text, ERR_LLM_NON_OBJECT_JSON
    if "{" in scan_target:
        return None, raw_text, ERR_LLM_JSON_TRUNCATED
    return None, raw_text, ERR_LLM_JSON_INVALID


def _extract_llm_parsed_and_text(result: Any) -> tuple[dict[str, Any] | None, str]:
    parsed, raw_text, _ = _recover_or_classify_structured_output(result, schema_name="")
    return parsed, raw_text


@dataclass
class _CircuitState:
    """Per-profile 3-strike consecutive-timeout circuit breaker state."""

    consecutive_timeouts: int = 0
    open_until_mono: float = 0.0


@dataclass
class _TurnState:
    """Ephemeral per-profile, per-turn in-memory state (never persisted raw to disk)."""

    scope_key: str
    data_dir: Path
    turn_key: tuple[str, str]
    turn_id: str
    session_id: str
    task_id: str
    platform: str
    model: str
    user_text: str
    constraints: PromptConstraints
    cached_cfg: CachedProfileConfig
    fork_origin: str = ""
    in_delegated_child: bool = False
    created_mono: float = field(default_factory=time.monotonic)
    ledger: EvidenceLedger = field(default_factory=EvidenceLedger)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    api_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    pre_verify_nudged: bool = False
    iter_ms: list[float] = field(default_factory=list)
    plugin_overhead_ms: float = 0.0
    fenced_response: str = ""
    settled: bool = False
    kpi_committed: bool = False
    async_dispatched: bool = False
    last_outcome: str = ""
    last_reason_codes: tuple[str, ...] = ()
    last_reflector_ms: float = 0.0
    last_correction_note: str = ""
    original_response: str = ""

    def clear_foreground(self) -> None:
        """Scrub in-memory tool excerpts once foreground settlement finishes."""
        with self.lock:
            self.settled = True
            self.fenced_response = ""
            self.ledger.clear_excerpts()


class ReflexionRuntime:
    """Coordinates Reflexion verification, remediation, episodic memory, and KPI telemetry."""

    def __init__(
        self,
        ctx: Any,
        *,
        registered_hold_stream: bool = False,
        aux_tasks_registered: bool = True,
    ) -> None:
        self.ctx = ctx
        self.registered_hold_stream: bool = bool(registered_hold_stream)
        self._aux_tasks_registered: bool = bool(aux_tasks_registered)
        self._cfg_cache = ProfileConfigCache(ttl_seconds=CONFIG_CACHE_TTL_SECONDS)
        self._turn_ref_salt: str = secrets.token_hex(16)

        # Leaf lock guarding _turns and _session_to_turn ONLY (never held across path_lock/ctx/LLM).
        self._turns_lock = threading.Lock()
        self._turns: dict[tuple[str, str], _TurnState] = {}
        self._session_to_turn: dict[tuple[str, str], tuple[str, str]] = {}

        # Per-profile TelemetryManager cache (preserves warn-once keys per profile).
        self._telemetry_lock = threading.Lock()
        self._telemetry_by_scope: dict[str, TelemetryManager] = {}

        # Bounded wall-clock LLM worker semaphore & per-profile circuit breaker (P0-1).
        self._inflight_llm_sem = threading.BoundedSemaphore(MAX_INFLIGHT_LLM_WORKERS)
        self._circuit_lock = threading.Lock()
        self._circuits: dict[str, _CircuitState] = {}

        # Bounded async_audit worker pool (max_workers=2, pending cap <= 32, P1-3).
        self._async_lock = threading.Lock()
        self._async_executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._async_futures: set[concurrent.futures.Future[Any]] = set()
        self._async_pending_count: int = 0
        self._closed: bool = False

    # ------------------------------------------------------------------
    # Profile-Safe Context & Config Helpers
    # ------------------------------------------------------------------

    def _data_dir(self) -> Path:
        """Resolve ``Path(self.ctx.state.data_dir)`` dynamically per call (str-safe under host mode)."""
        return Path(self.ctx.state.data_dir)

    def _telemetry(self, data_dir: Path) -> TelemetryManager:
        resolved = Path(data_dir)
        scope = _scope_key(resolved)
        with self._telemetry_lock:
            mgr = self._telemetry_by_scope.get(scope)
            if mgr is None:
                if len(self._telemetry_by_scope) >= MAX_CACHED_TELEMETRY_SCOPES:
                    self._telemetry_by_scope.clear()
                mgr = TelemetryManager(resolved)
                self._telemetry_by_scope[scope] = mgr
            return mgr

    def emit_startup_log(self, cfg: ReflexionConfig) -> None:
        """Emit the single low-volume ``INFO`` startup milestone without touching disk."""
        logging.getLogger(LOGGER_NAME).info(
            "event=plugin_startup version=%s stream_mode=%s hold_stream=%s",
            PLUGIN_VERSION,
            cfg.stream_mode,
            "true" if self.registered_hold_stream else "false",
        )

    def _safe_fork_origin(self) -> str:
        fn = getattr(self.ctx, "fork_origin", None)
        if callable(fn):
            try:
                val = fn()
                return str(val).strip() if isinstance(val, str) else (str(val).strip() if val else "")
            except Exception:
                return ""
        return ""

    def _safe_in_delegated_child(self) -> bool:
        fn = getattr(self.ctx, "in_delegated_child", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return False
        return False

    def _safe_session_source(self) -> str:
        fn = getattr(self.ctx, "session_source", None)
        if callable(fn):
            try:
                val = fn()
                return str(val or "").strip().lower()
            except Exception:
                return ""
        return ""

    def _check_stream_mode_drift(self, data_dir: Path, cfg: ReflexionConfig) -> None:
        """Warn once if live ``stream_mode == 'hold'`` drifted from ``registered_hold_stream`` (P2-2)."""
        wants_hold = cfg.stream_mode == "hold"
        if wants_hold != self.registered_hold_stream:
            self._telemetry(data_dir).log_warning_once(
                key=f"stream_mode_drift:{cfg.stream_mode}:{self.registered_hold_stream}",
                event="config_drift",
                code=STREAM_MODE_RELOAD_REQUIRED,
                configured_mode=cfg.stream_mode,
                registered_hold=self.registered_hold_stream,
            )

    def _resolve_split_cap(self, cached_cfg: CachedProfileConfig, platform: str) -> int | None:
        """Compute single-bubble safe edit character cap when gateway streaming is active (P0-5, P1-B)."""
        if self.registered_hold_stream:
            return None
        plat = (platform or "").strip().lower()
        cap = SAFE_RECONCILE_EDIT_CHARS.get(plat)
        if cap is None:
            return None
        if not cached_cfg.is_streaming(plat):
            return None
        return cap

    def _is_cli_append_note_mode(self, cached_cfg: CachedProfileConfig, platform: str) -> bool:
        """Enable classic CLI ``append_note`` only on interactive streaming REPL turns (P1-6)."""
        if cached_cfg.cfg.cli_stream_patch_style != "append_note":
            return False
        if self.registered_hold_stream:
            return False
        if (platform or "").strip().lower() != "cli":
            return False
        if self._safe_session_source() == "oneshot":
            return False
        if os.environ.get(SINGLE_QUERY_ENV_VAR, "").strip() == "1":
            return False
        if _gw_get_session_env is not None:
            try:
                if str(_gw_get_session_env(SINGLE_QUERY_ENV_VAR, "") or "").strip() == "1":
                    return False
            except Exception:
                pass
        display_cfg = cached_cfg.raw_host_cfg.get("display")
        if isinstance(display_cfg, Mapping) and "streaming" in display_cfg:
            raw_stream = display_cfg.get("streaming")
            if raw_stream is False:
                return False
            if isinstance(raw_stream, str) and raw_stream.strip().lower() in _FALSY_STRINGS:
                return False
        return True

    # ------------------------------------------------------------------
    # Turn Registry & Idempotent KPI Settlement (Leaf Lock Only)
    # ------------------------------------------------------------------

    @staticmethod
    def _make_turn_key(
        scope: str,
        *,
        turn_id: str = "",
        session_id: str = "",
        task_id: str = "",
    ) -> tuple[str, str]:
        clean_turn = (turn_id or "").strip()
        if clean_turn:
            return (scope, clean_turn)
        clean_sess = (session_id or "").strip()
        if clean_sess:
            return (scope, f"sess:{clean_sess}")
        clean_task = (task_id or "").strip()
        if clean_task:
            return (scope, f"task:{clean_task}")
        return (scope, "anon:default")

    def _drop_turn_unlocked(self, turn_key: tuple[str, str]) -> _TurnState | None:
        """Remove ``turn_key`` and its secondary session index entry (caller holds ``_turns_lock``)."""
        state = self._turns.pop(turn_key, None)
        if state is not None and state.session_id:
            sess_key = (state.scope_key, state.session_id)
            if self._session_to_turn.get(sess_key) == turn_key:
                self._session_to_turn.pop(sess_key, None)
        return state

    def _evict_expired_and_cap_unlocked(
        self,
        now_mono: float,
        *,
        reserve_slots: int = 0,
    ) -> list[_TurnState]:
        """Evict TTL-expired and LRU-overflow turns (caller MUST hold ``_turns_lock``)."""
        evicted_unsettled: list[_TurnState] = []
        cutoff = now_mono - TURN_STATE_TTL_SECONDS

        expired_keys = [k for k, st in self._turns.items() if st.created_mono < cutoff]
        for key in expired_keys:
            st = self._drop_turn_unlocked(key)
            if st is not None and not st.kpi_committed and not st.async_dispatched:
                evicted_unsettled.append(st)

        max_allowed = max(1, MAX_INFLIGHT_TURNS - max(0, reserve_slots))
        if len(self._turns) > max_allowed:
            overflow = len(self._turns) - max_allowed
            # Prefer evicting already-settled turns first, then oldest created_mono.
            ordered = sorted(
                self._turns.items(),
                key=lambda kv: (0 if kv[1].kpi_committed else 1, kv[1].created_mono),
            )
            for key, _ in ordered[:overflow]:
                st = self._drop_turn_unlocked(key)
                if st is not None and not st.kpi_committed and not st.async_dispatched:
                    evicted_unsettled.append(st)

        return evicted_unsettled

    def _register_turn(self, state: _TurnState) -> list[_TurnState]:
        """Insert ``state`` into registry and return any prior unsettled turns to settle."""
        now_mono = time.monotonic()
        unsettled_to_close: list[_TurnState] = []
        with self._turns_lock:
            if state.session_id:
                prev_key = self._session_to_turn.pop((state.scope_key, state.session_id), None)
                if prev_key is not None:
                    prev = self._drop_turn_unlocked(prev_key)
                    if prev is not None and not prev.kpi_committed and not prev.async_dispatched:
                        unsettled_to_close.append(prev)

            existing = self._drop_turn_unlocked(state.turn_key)
            if existing is not None and not existing.kpi_committed and not existing.async_dispatched:
                unsettled_to_close.append(existing)

            unsettled_to_close.extend(self._evict_expired_and_cap_unlocked(now_mono, reserve_slots=1))

            self._turns[state.turn_key] = state
            # Secondary index ONLY when bool(session_id.strip()) (P2-2).
            if state.session_id:
                self._session_to_turn[(state.scope_key, state.session_id)] = state.turn_key
        return unsettled_to_close

    def _lookup_turn(
        self,
        scope: str,
        *,
        turn_id: str = "",
        session_id: str = "",
        task_id: str = "",
    ) -> _TurnState | None:
        clean_turn = (turn_id or "").strip()
        clean_sess = (session_id or "").strip()
        clean_task = (task_id or "").strip()
        with self._turns_lock:
            if clean_turn:
                found = self._turns.get((scope, clean_turn))
                if found is not None:
                    return found
            if clean_sess:
                mapped_key = self._session_to_turn.get((scope, clean_sess))
                if mapped_key is not None:
                    found = self._turns.get(mapped_key)
                    if found is not None:
                        return found
                found = self._turns.get((scope, f"sess:{clean_sess}"))
                if found is not None:
                    return found
            if clean_task:
                return self._turns.get((scope, f"task:{clean_task}"))
            if not clean_turn and not clean_sess and not clean_task:
                return self._turns.get((scope, "anon:default"))
            return None

    def _lookup_turn_by_session(self, scope: str, session_id: str) -> _TurnState | None:
        clean_sess = (session_id or "").strip()
        if not clean_sess:
            return None
        with self._turns_lock:
            mapped_key = self._session_to_turn.get((scope, clean_sess))
            if mapped_key is None:
                return None
            return self._turns.get(mapped_key)

    def _pop_turn(
        self,
        scope: str,
        *,
        turn_id: str = "",
        session_id: str = "",
        task_id: str = "",
    ) -> _TurnState | None:
        clean_turn = (turn_id or "").strip()
        clean_sess = (session_id or "").strip()
        clean_task = (task_id or "").strip()
        with self._turns_lock:
            if clean_turn and (scope, clean_turn) in self._turns:
                return self._drop_turn_unlocked((scope, clean_turn))
            if clean_sess:
                mapped_key = self._session_to_turn.get((scope, clean_sess))
                if mapped_key is not None and mapped_key in self._turns:
                    # Guard against popping a newer turn when caller supplied a stale non-matching turn_id.
                    candidate = self._turns[mapped_key]
                    if not clean_turn or not candidate.turn_id or candidate.turn_id == clean_turn:
                        return self._drop_turn_unlocked(mapped_key)
                if not clean_turn and (scope, f"sess:{clean_sess}") in self._turns:
                    return self._drop_turn_unlocked((scope, f"sess:{clean_sess}"))
            if clean_task and (scope, f"task:{clean_task}") in self._turns:
                return self._drop_turn_unlocked((scope, f"task:{clean_task}"))
            if not clean_turn and not clean_sess and not clean_task:
                return self._drop_turn_unlocked((scope, "anon:default"))
            return None

    def _settle_turn(
        self,
        turn_state: _TurnState,
        *,
        outcome: str,
        reason_codes: tuple[str, ...] = (),
        tier1_ms: float = 0.0,
        verifier_ms: float = 0.0,
        iter_ms: tuple[float, ...] = (),
        total_ms: float = 0.0,
        evidence_items: int | None = None,
        aux_tokens: int = 0,
        aux_stage_timeouts: int = 0,
    ) -> None:
        """Atomically commit turn KPI settlement at most once (never holding in-memory locks over IO)."""
        with turn_state.lock:
            if turn_state.kpi_committed:
                return
            turn_state.kpi_committed = True
            turn_state.settled = True
            eff_platform = turn_state.platform or "cli"
            eff_turn_id = turn_state.turn_id
            eff_pre_verify = turn_state.pre_verify_nudged
            eff_evidence = (
                turn_state.ledger.tool_call_count if evidence_items is None else int(evidence_items)
            )
            cfg = turn_state.cached_cfg.cfg
            data_dir = turn_state.data_dir

        settlement = TurnSettlement(
            outcome=outcome,
            platform=eff_platform,
            reason_codes=reason_codes,
            tier1_ms=tier1_ms,
            verifier_ms=verifier_ms,
            iter_ms=iter_ms,
            total_ms=total_ms,
            evidence_items=eff_evidence,
            aux_tokens=aux_tokens,
            aux_stage_timeouts=aux_stage_timeouts,
            pre_verify_nudged=eff_pre_verify,
            turn_ref=hash_turn_ref(eff_turn_id, self._turn_ref_salt),
        )
        telemetry_mgr = self._telemetry(data_dir)
        try:
            telemetry_mgr.commit_settlement(
                settlement,
                kpi_log_interval_turns=cfg.kpi_log_interval_turns,
                rolling_window=cfg.rolling_window,
            )
        except Exception as exc:
            telemetry_mgr.log_warning_once(
                key=f"settlement_io:{type(exc).__name__}",
                event="telemetry_io_error",
                code="TELEMETRY_COMMIT_FAILED",
                error_type=type(exc).__name__,
            )

    def _settle_aborted_turns(self, turns: list[_TurnState]) -> None:
        for stale in turns:
            with stale.lock:
                overhead_ms = stale.plugin_overhead_ms
                ev_count = stale.ledger.tool_call_count
            self._settle_turn(
                stale,
                outcome=OUTCOME_SKIPPED,
                reason_codes=(SKIP_ABORTED_OR_EMPTY,),
                total_ms=overhead_ms,
                evidence_items=ev_count,
            )
            stale.clear_foreground()

    # ------------------------------------------------------------------
    # Bounded Wall-Clock LLM Waiter & 3-Strike Circuit Breaker (P0-1)
    # ------------------------------------------------------------------

    def _is_circuit_open(self, scope: str) -> bool:
        now = time.monotonic()
        with self._circuit_lock:
            state = self._circuits.get(scope)
            if state is None or state.open_until_mono <= 0.0:
                return False
            if now < state.open_until_mono:
                return True
            state.open_until_mono = 0.0
            state.consecutive_timeouts = 0
            return False

    def _record_circuit_outcome(self, *, scope: str, timed_out: bool) -> None:
        tripped_now = False
        strikes = 0
        with self._circuit_lock:
            state = self._circuits.get(scope)
            if state is None:
                if not timed_out:
                    return
                if len(self._circuits) >= MAX_CACHED_TELEMETRY_SCOPES:
                    self._circuits.clear()
                state = _CircuitState()
                self._circuits[scope] = state

            if not timed_out:
                state.consecutive_timeouts = 0
                state.open_until_mono = 0.0
            else:
                state.consecutive_timeouts += 1
                strikes = state.consecutive_timeouts
                now = time.monotonic()
                if strikes >= CIRCUIT_BREAKER_STRIKE_THRESHOLD:
                    if state.open_until_mono <= now:
                        tripped_now = True
                    state.open_until_mono = now + CIRCUIT_BREAKER_COOLDOWN_SECONDS

        if tripped_now:
            logging.getLogger(LOGGER_NAME).warning(
                "event=circuit_trip code=%s strikes=%d cooldown_s=%.1f",
                CIRCUIT_OPEN_CODE,
                strikes,
                CIRCUIT_BREAKER_COOLDOWN_SECONDS,
            )

    def _call_llm_bounded(
        self,
        *,
        task_slot: str,
        purpose: str,
        instructions: str,
        input_text: str,
        json_schema: dict[str, Any],
        schema_name: str,
        stage_budget_ms: int,
        max_tokens: int,
        data_dir: Path | None = None,
    ) -> BoundedLlmResponse:
        """Execute ``ctx.llm.complete_structured`` under a hard plugin-owned wall-clock deadline."""
        resolved_dir = data_dir if data_dir is not None else self._data_dir()
        scope = _scope_key(resolved_dir)

        if stage_budget_ms <= 0:
            return BoundedLlmResponse(
                ok=False,
                parsed=None,
                timed_out=True,
                error_type="StageBudgetExhausted",
                duration_ms=0.0,
                total_tokens=0,
                error_code=ERR_LLM_BUDGET_EXHAUSTED,
            )

        if self._is_circuit_open(scope):
            return BoundedLlmResponse(
                ok=False,
                parsed=None,
                timed_out=True,
                error_type="CircuitBreakerOpen",
                duration_ms=0.0,
                total_tokens=0,
                error_code=ERR_LLM_CIRCUIT_OPEN,
            )

        llm_facade = getattr(self.ctx, "llm", None)
        complete_fn = getattr(llm_facade, "complete_structured", None) if llm_facade is not None else None
        if not callable(complete_fn):
            return BoundedLlmResponse(
                ok=False,
                parsed=None,
                timed_out=False,
                error_type="LlmUnavailable",
                duration_ms=0.0,
                total_tokens=0,
                error_code=ERR_LLM_UNAVAILABLE,
            )

        aux_task = AUX_TASK_VERIFIER if task_slot == "verifier" else AUX_TASK_REFLECTOR
        stage_timeout_s = max(MIN_DIRECT_WAIT_TIMEOUT_S, float(stage_budget_ms) / 1000.0)

        if not self._inflight_llm_sem.acquire(blocking=False):
            self._record_circuit_outcome(scope=scope, timed_out=True)
            return BoundedLlmResponse(
                ok=False,
                parsed=None,
                timed_out=True,
                error_type="MaxInflightWorkersExceeded",
                duration_ms=0.0,
                total_tokens=0,
                error_code=ERR_LLM_CIRCUIT_OPEN,
            )

        done_event = threading.Event()
        outcome_box: dict[str, Any] = {}

        def _worker() -> None:
            try:
                opt_llm_kwargs: dict[str, Any] = {"purpose": purpose}
                if self._aux_tasks_registered:
                    opt_llm_kwargs["task"] = aux_task
                outcome_box["result"], _ = call_with_supported_kwargs(
                    complete_fn,
                    lambda **kw: complete_fn(
                        instructions=instructions,
                        input=[{"type": "text", "text": input_text}],
                        json_schema=json_schema,
                        schema_name=schema_name,
                        temperature=0.0,
                        max_tokens=int(max_tokens),
                        timeout=stage_timeout_s,
                        **kw,
                    ),
                    optional_kwargs=opt_llm_kwargs,
                )
            except BaseException as exc:  # pragma: no cover - captured & classified on caller thread
                outcome_box["exc"] = exc
            finally:
                try:
                    self._inflight_llm_sem.release()
                finally:
                    done_event.set()

        copied_ctx = contextvars.copy_context()
        thread = threading.Thread(
            target=copied_ctx.run,
            args=(_worker,),
            name=f"hermes-reflexion-{aux_task}",
            daemon=True,
        )

        t0_ns = time.perf_counter_ns()
        try:
            thread.start()
        except BaseException as exc:
            self._inflight_llm_sem.release()
            elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 3)
            return BoundedLlmResponse(
                ok=False,
                parsed=None,
                timed_out=False,
                error_type=type(exc).__name__,
                duration_ms=elapsed_ms,
                total_tokens=0,
                error_code=ERR_LLM_PROVIDER_ERROR,
            )

        completed = done_event.wait(timeout=stage_timeout_s)
        elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 3)

        if not completed or not done_event.is_set():
            self._record_circuit_outcome(scope=scope, timed_out=True)
            return BoundedLlmResponse(
                ok=False,
                parsed=None,
                timed_out=True,
                error_type="WallClockTimeoutError",
                duration_ms=elapsed_ms,
                total_tokens=0,
                error_code=ERR_LLM_DEADLINE_TIMEOUT,
            )

        exc = outcome_box.get("exc")
        if exc is not None:
            if isinstance(exc, ValueError) and "did not match schema" in str(exc):
                cause = getattr(exc, "__cause__", None)
                has_empty_path = (
                    cause is not None
                    and hasattr(cause, "path")
                    and not getattr(cause, "path", None)
                )
                cause_instance = getattr(cause, "instance", None) if has_empty_path else None
                if has_empty_path and isinstance(cause_instance, Mapping):
                    normalized = _normalize_structured_payload(dict(cause_instance), schema_name)
                    if normalized is not None:
                        self._record_circuit_outcome(scope=scope, timed_out=False)
                        return BoundedLlmResponse(
                            ok=True,
                            parsed=normalized,
                            raw_text="",
                            timed_out=False,
                            error_type=None,
                            duration_ms=elapsed_ms,
                            total_tokens=0,
                            error_code=None,
                        )
                self._record_circuit_outcome(scope=scope, timed_out=False)
                return BoundedLlmResponse(
                    ok=False,
                    parsed=None,
                    timed_out=False,
                    error_type=type(exc).__name__,
                    duration_ms=elapsed_ms,
                    total_tokens=0,
                    error_code=ERR_LLM_SCHEMA_INVALID,
                )

            is_timeout = _is_llm_timeout_exception(exc)
            self._record_circuit_outcome(scope=scope, timed_out=is_timeout)
            if is_timeout:
                exc_error_code = ERR_LLM_DEADLINE_TIMEOUT
            elif _is_llm_unavailable_exception(exc):
                exc_error_code = ERR_LLM_UNAVAILABLE
            else:
                exc_error_code = ERR_LLM_PROVIDER_ERROR
            return BoundedLlmResponse(
                ok=False,
                parsed=None,
                timed_out=is_timeout,
                error_type=type(exc).__name__,
                duration_ms=elapsed_ms,
                total_tokens=0,
                error_code=exc_error_code,
            )

        raw_result = outcome_box.get("result")
        tokens = _extract_llm_total_tokens(raw_result)
        parsed_dict, raw_text, parse_error_code = _recover_or_classify_structured_output(
            raw_result,
            schema_name=schema_name,
        )
        self._record_circuit_outcome(scope=scope, timed_out=False)

        if parsed_dict is None:
            return BoundedLlmResponse(
                ok=False,
                parsed=None,
                raw_text=raw_text,
                timed_out=False,
                error_type="StructuredParseError",
                duration_ms=elapsed_ms,
                total_tokens=tokens,
                error_code=parse_error_code or ERR_LLM_JSON_INVALID,
            )

        return BoundedLlmResponse(
            ok=True,
            parsed=parsed_dict,
            raw_text=raw_text,
            timed_out=False,
            error_type=None,
            duration_ms=elapsed_ms,
            total_tokens=tokens,
            error_code=None,
        )

    def _make_llm_runner(self, data_dir: Path) -> Callable[..., BoundedLlmResponse]:
        def _runner(
            *,
            task_slot: str,
            purpose: str,
            instructions: str,
            input_text: str,
            json_schema: dict[str, Any],
            schema_name: str,
            stage_budget_ms: int,
            max_tokens: int,
        ) -> BoundedLlmResponse:
            return self._call_llm_bounded(
                task_slot=task_slot,
                purpose=purpose,
                instructions=instructions,
                input_text=input_text,
                json_schema=json_schema,
                schema_name=schema_name,
                stage_budget_ms=stage_budget_ms,
                max_tokens=max_tokens,
                data_dir=data_dir,
            )

        return _runner

    def _persist_lesson_safely(
        self,
        *,
        ctx_for_redact: Any,
        data_dir: Path,
        session_id: str,
        platform: str,
        tool_names: tuple[str, ...],
        reason_code: str,
        raw_lesson: str,
        cfg: ReflexionConfig,
    ) -> None:
        if not raw_lesson or cfg.memory_window_omega <= 0:
            return
        norm_code = str(reason_code or "").strip().upper()
        safe_reason = (
            "GROUNDING_REFLECTION"
            if not norm_code or norm_code.startswith("ERR_LLM_")
            else reason_code
        )
        try:
            EpisodicMemoryStore(Path(data_dir) / EPISODIC_MEMORY_FILENAME).record_lesson(
                ctx=ctx_for_redact,
                session_id=session_id,
                platform=platform,
                tool_names=tool_names,
                reason_code=safe_reason,
                raw_lesson=raw_lesson,
                omega=cfg.memory_window_omega,
                ttl_hours=cfg.memory_ttl_hours,
                cross_session=cfg.cross_session_memory,
            )
        except Exception as exc:
            self._telemetry(data_dir).log_warning_once(
                key=f"memory_io:{type(exc).__name__}",
                event="episodic_memory_error",
                code="EPISODIC_WRITE_FAILED",
                error_type=type(exc).__name__,
            )

    # ------------------------------------------------------------------
    # Shared Verification + Reflection Pipeline (Foreground & Async Audit)
    # ------------------------------------------------------------------

    def _run_verification_pipeline(
        self,
        *,
        turn_state: _TurnState,
        fenced_response: str,
        user_text: str,
        constraints: PromptConstraints,
        ledger_snap: EvidenceLedger,
        prior_iter_ms: tuple[float, ...],
        prior_overhead_ms: float,
        pre_verify_nudged: bool,
        fork_origin: str,
        in_delegated_child: bool,
        force_reflection_only: bool,
        split_cap: int | None,
        pre_split_blocked: bool,
        t0_ns: int,
        ctx_for_redact: Any,
    ) -> str | None:
        """Run Tier-0 -> Tier-1 -> Tier-2 -> M_sr & Monotonic Gate, settling turn once."""
        cached_cfg = turn_state.cached_cfg
        cfg = cached_cfg.cfg
        data_dir = turn_state.data_dir
        scope = turn_state.scope_key
        eff_platform = turn_state.platform or "cli"
        eff_session = turn_state.session_id

        t0_decision = evaluate_tier0(
            fenced_response=fenced_response,
            constraints=constraints,
            ledger=ledger_snap,
            cfg=cfg,
            fork_origin=fork_origin,
            in_delegated_child=in_delegated_child,
            pre_verify_nudged=pre_verify_nudged,
        )
        if not t0_decision.eligible:
            total_ms = prior_overhead_ms + (time.perf_counter_ns() - t0_ns) / 1_000_000.0
            self._settle_turn(
                turn_state,
                outcome=OUTCOME_SKIPPED,
                reason_codes=(t0_decision.skip_code or SKIP_NO_GROUNDING_SURFACE,),
                total_ms=total_ms,
                evidence_items=ledger_snap.tool_call_count,
            )
            return None

        tier1 = evaluate_tier1(
            fenced_response=fenced_response,
            constraints=constraints,
            ledger=ledger_snap,
        )

        turn_budget_ms = cached_cfg.effective_budget_ms()
        elapsed_before_t2_ms = int((time.perf_counter_ns() - t0_ns) / 1_000_000.0)
        verifier_budget_ms = max(0, turn_budget_ms - elapsed_before_t2_ms)
        llm_runner = self._make_llm_runner(data_dir)

        verdict = run_tier2_verifier(
            ctx=ctx_for_redact,
            llm_runner=llm_runner,
            user_text=user_text,
            constraints=constraints,
            ledger=ledger_snap,
            fenced_response=fenced_response,
            tier1=tier1,
            cfg=cfg,
            budget_ms=verifier_budget_ms,
            circuit_open=self._is_circuit_open(scope),
        )

        if verdict.llm_timed_out:
            total_ms = prior_overhead_ms + (time.perf_counter_ns() - t0_ns) / 1_000_000.0
            self._settle_turn(
                turn_state,
                outcome=OUTCOME_VERIFIER_TIMEOUT,
                reason_codes=verdict.reason_codes,
                tier1_ms=verdict.tier1_ms,
                verifier_ms=verdict.verifier_ms,
                iter_ms=prior_iter_ms,
                total_ms=total_ms,
                evidence_items=ledger_snap.tool_call_count,
                aux_tokens=verdict.aux_tokens,
            )
            return None

        if verdict.llm_errored:
            total_ms = prior_overhead_ms + (time.perf_counter_ns() - t0_ns) / 1_000_000.0
            self._settle_turn(
                turn_state,
                outcome=OUTCOME_VERIFIER_ERROR,
                reason_codes=verdict.reason_codes,
                tier1_ms=verdict.tier1_ms,
                verifier_ms=verdict.verifier_ms,
                iter_ms=prior_iter_ms,
                total_ms=total_ms,
                evidence_items=ledger_snap.tool_call_count,
                aux_tokens=verdict.aux_tokens,
            )
            return None

        aux_timeouts = 1 if verdict.aux_stage_timeout else 0

        if not verdict.flagged:
            total_ms = prior_overhead_ms + (time.perf_counter_ns() - t0_ns) / 1_000_000.0
            if pre_verify_nudged:
                self._settle_turn(
                    turn_state,
                    outcome=OUTCOME_PATCHED,
                    reason_codes=(PRE_VERIFY_RETRY_RESOLVED,),
                    tier1_ms=verdict.tier1_ms,
                    verifier_ms=verdict.verifier_ms,
                    iter_ms=prior_iter_ms,
                    total_ms=total_ms,
                    evidence_items=ledger_snap.tool_call_count,
                    aux_tokens=verdict.aux_tokens,
                    aux_stage_timeouts=aux_timeouts,
                )
            else:
                self._settle_turn(
                    turn_state,
                    outcome=OUTCOME_CLEAN,
                    reason_codes=(),
                    tier1_ms=verdict.tier1_ms,
                    verifier_ms=verdict.verifier_ms,
                    iter_ms=prior_iter_ms,
                    total_ms=total_ms,
                    evidence_items=ledger_snap.tool_call_count,
                    aux_tokens=verdict.aux_tokens,
                    aux_stage_timeouts=aux_timeouts,
                )
            return None

        reflection_only = False
        reflection_only_reason: str | None = None
        if force_reflection_only or cfg.stream_mode in ("observe_only", "async_audit"):
            reflection_only = True
        elif pre_split_blocked:
            reflection_only = True
            reflection_only_reason = SPLIT_EDIT_GUARD

        cli_append_note = (
            False
            if reflection_only
            else self._is_cli_append_note_mode(cached_cfg, eff_platform)
        )
        elapsed_after_verify_ms = int((time.perf_counter_ns() - t0_ns) / 1_000_000.0)
        remaining_budget_ms = max(0, turn_budget_ms - elapsed_after_verify_ms)

        # Mode-dependent reflector budget: async (background) gets the larger async budget;
        # inline (foreground) modes stay snappy.
        eff_reflector_timeout_ms = (
            cfg.async_reflector_timeout_ms
            if cfg.stream_mode in ("async_audit", "async_edit")
            else cfg.reflector_timeout_ms
        )

        patch_outcome = run_reflector_and_gate(
            ctx=ctx_for_redact,
            llm_runner=llm_runner,
            user_text=user_text,
            constraints=constraints,
            ledger=ledger_snap,
            fenced_response=fenced_response,
            verdict=verdict,
            cfg=cfg,
            remaining_budget_ms=remaining_budget_ms,
            reflection_only=reflection_only,
            reflection_only_reason=reflection_only_reason,
            split_cap=split_cap,
            cli_append_note_mode=cli_append_note,
            reflector_timeout_ms=eff_reflector_timeout_ms,
        )

        if patch_outcome.reflection_lesson:
            primary_reason = next(
                (
                    code
                    for code in (
                        *verdict.reason_codes,
                        *(iss.code for iss in verdict.issues),
                        *patch_outcome.reason_codes,
                    )
                    if code and not str(code).strip().upper().startswith("ERR_LLM_")
                ),
                "GROUNDING_REFLECTION",
            )
            self._persist_lesson_safely(
                ctx_for_redact=ctx_for_redact,
                data_dir=data_dir,
                session_id=eff_session,
                platform=eff_platform,
                tool_names=ledger_snap.tool_names(),
                reason_code=primary_reason,
                raw_lesson=patch_outcome.reflection_lesson,
                cfg=cfg,
            )

        combined_iters = prior_iter_ms + patch_outcome.iter_ms
        total_ms = prior_overhead_ms + (time.perf_counter_ns() - t0_ns) / 1_000_000.0
        self._settle_turn(
            turn_state,
            outcome=patch_outcome.outcome,
            reason_codes=patch_outcome.reason_codes,
            tier1_ms=verdict.tier1_ms,
            verifier_ms=verdict.verifier_ms,
            iter_ms=combined_iters,
            total_ms=total_ms,
            evidence_items=ledger_snap.tool_call_count,
            aux_tokens=verdict.aux_tokens + patch_outcome.aux_tokens,
            aux_stage_timeouts=aux_timeouts,
        )

        with turn_state.lock:
            turn_state.last_outcome = patch_outcome.outcome
            turn_state.last_reason_codes = tuple(patch_outcome.reason_codes)
            turn_state.last_reflector_ms = float(sum(patch_outcome.iter_ms)) if patch_outcome.iter_ms else 0.0
            turn_state.last_correction_note = patch_outcome.correction_note or ""

        if patch_outcome.outcome == OUTCOME_PATCHED and patch_outcome.patched_text:
            return patch_outcome.patched_text
        return None

    # ------------------------------------------------------------------
    # Background Async Audit Pool (P1-3)
    # ------------------------------------------------------------------

    def _ensure_async_executor_unlocked(self) -> concurrent.futures.ThreadPoolExecutor:
        if self._async_executor is None:
            self._async_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=ASYNC_AUDIT_MAX_WORKERS,
                thread_name_prefix="hermes-reflexion-audit",
            )
        return self._async_executor

    def _submit_async_audit(
        self,
        *,
        turn_state: _TurnState,
        scrubbed_user_text: str,
        constraints: PromptConstraints,
        scrubbed_ledger: EvidenceLedger,
        scrubbed_response: str,
        prior_overhead_ms: float,
        reflection_only: bool = True,
        followup: bool = False,
    ) -> None:
        with self._async_lock:
            if self._closed or self._async_pending_count >= ASYNC_AUDIT_MAX_PENDING:
                saturated = True
            else:
                saturated = False
                self._async_pending_count += 1
                turn_state.async_dispatched = True
                executor = self._ensure_async_executor_unlocked()

        if saturated:
            self._settle_turn(
                turn_state,
                outcome=OUTCOME_SKIPPED,
                reason_codes=(SKIP_ASYNC_QUEUE_SATURATED,),
                total_ms=prior_overhead_ms,
                evidence_items=scrubbed_ledger.tool_call_count,
            )
            return

        # async_edit: deliver the correction AFTER the reply via the adapter's post-delivery
        # callback (the same mechanism run_goals uses). Resolve the target on THIS thread, where
        # the session context is bound, before handing the job to the executor.
        turn_state.original_response = scrubbed_response
        delivery = self._resolve_post_delivery() if followup else None

        def _audit_job() -> str | None:
            t_job_ns = time.perf_counter_ns()
            try:
                patched = self._run_verification_pipeline(
                    turn_state=turn_state,
                    fenced_response=scrubbed_response,
                    user_text=scrubbed_user_text,
                    constraints=constraints,
                    ledger_snap=scrubbed_ledger,
                    prior_iter_ms=(),
                    prior_overhead_ms=prior_overhead_ms,
                    pre_verify_nudged=False,
                    fork_origin="",
                    in_delegated_child=False,
                    force_reflection_only=reflection_only,
                    split_cap=None,
                    pre_split_blocked=False,
                    t0_ns=t_job_ns,
                    ctx_for_redact=self.ctx,
                )
                # Fallback only when no post-delivery channel exists: post directly (may misorder).
                if followup and delivery is None and patched:
                    self._maybe_post_correction(turn_state, patched)
                return patched
            except Exception as exc:
                self._telemetry(turn_state.data_dir).log_warning_once(
                    key=f"async_audit_err:{type(exc).__name__}",
                    event="async_audit_error",
                    code="ASYNC_AUDIT_FAILED",
                    error_type=type(exc).__name__,
                )
                total_ms = prior_overhead_ms + (time.perf_counter_ns() - t_job_ns) / 1_000_000.0
                self._settle_turn(
                    turn_state,
                    outcome=OUTCOME_VERIFIER_ERROR,
                    reason_codes=(ERR_LLM_PROVIDER_ERROR,),
                    total_ms=total_ms,
                    evidence_items=scrubbed_ledger.tool_call_count,
                )
                return None

        copied_ctx = contextvars.copy_context()
        try:
            fut = executor.submit(copied_ctx.run, _audit_job)
        except Exception:
            with self._async_lock:
                self._async_pending_count = max(0, self._async_pending_count - 1)
            turn_state.async_dispatched = False
            self._settle_turn(
                turn_state,
                outcome=OUTCOME_SKIPPED,
                reason_codes=(SKIP_ASYNC_QUEUE_SATURATED,),
                total_ms=prior_overhead_ms,
                evidence_items=scrubbed_ledger.tool_call_count,
            )
            return

        with self._async_lock:
            self._async_futures.add(fut)

        def _on_done(done_fut: concurrent.futures.Future[Any]) -> None:
            with self._async_lock:
                self._async_futures.discard(done_fut)
                self._async_pending_count = max(0, self._async_pending_count - 1)

        fut.add_done_callback(_on_done)

        if followup and delivery is not None:
            self._register_post_delivery(turn_state, fut, delivery)

    @staticmethod
    def _minimal_correction(original: str, patched: str) -> str:
        """Return only the changed sentence(s) of ``patched`` vs ``original`` — the contradiction fix.

        The follow-up should show just the corrected claim, not re-post the whole reply. Falls
        back to the full patch when the diff is empty or implausibly large (e.g. a full rewrite).
        """
        if not original or not patched or original.strip() == patched.strip():
            return patched
        try:
            def _sents(t: str) -> list[str]:
                return [p.strip() for p in re.split(r"(?<=[.!?])\s+|\n+", t.strip()) if p.strip()]

            a, b = _sents(original), _sents(patched)
            changed: list[str] = []
            for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(a=a, b=b).get_opcodes():
                if tag in ("replace", "insert"):
                    changed.extend(b[j1:j2])
            text = " ".join(s for s in changed if s).strip()
            if not text or len(text) > max(400, int(len(patched) * 0.6)):
                return patched
            return text
        except Exception:
            return patched

    def _choose_correction(self, turn_state: _TurnState, patched: str) -> str:
        """Pick the standalone correction text: the model's ``correction_note`` (minimal fix) when
        present, else a diff of original vs patch (``minimal`` scope), else the full patch."""
        note = (getattr(turn_state, "last_correction_note", "") or "").strip()
        if note:
            if len(note) > CORRECTION_NOTE_MAX_CHARS:
                note = note[:CORRECTION_NOTE_MAX_CHARS].rsplit(" ", 1)[0].rstrip() + "…"
            return note
        if getattr(turn_state.cached_cfg.cfg, "correction_scope", "minimal") == "minimal":
            return self._minimal_correction(getattr(turn_state, "original_response", ""), patched)
        return patched

    def _correction_text(
        self, turn_state: _TurnState, corrected_text: str, *, elapsed_ms: int | None = None
    ) -> str | None:
        """Gate + format the async_edit follow-up text; ``None`` when suppressed.

        Only a hard ``EVIDENCE_CONTRADICTION`` (never soft ``UNSUPPORTED_FABRICATION``), on a
        deliverable platform, within ``async_edit_max_age_ms`` (measured from turn start, a
        staleness guard). ``elapsed_ms`` is the SHOWN time-to-correct — callers that know when
        the reply was delivered pass the reply→correction gap; when omitted it falls back to
        time since turn start (used only by the direct-post fallback).
        """
        try:
            cfg = turn_state.cached_cfg.cfg
            codes = set(getattr(turn_state, "last_reason_codes", ()) or ())
            if not (codes & HARD_CONTRADICTION_CODES):
                return None
            plat = (turn_state.platform or "").strip().lower()
            if plat in NON_DELIVERABLE_PLATFORMS:
                return None
            age_ms = max(0, int((time.monotonic() - turn_state.created_mono) * 1000))
            if age_ms > int(cfg.async_edit_max_age_ms):
                return None
            shown_ms = age_ms if elapsed_ms is None else max(0, int(elapsed_ms))
            marker = CORRECTION_MARKER + (f" in {shown_ms}ms" if cfg.correction_show_latency else "")
            body = f"{str(corrected_text).rstrip()}\n\n{marker}"
            return str(cfg.correction_followup_template).replace("{body}", body)
        except Exception:
            return None

    def _resolve_post_delivery(self) -> tuple[Any, str, Any] | None:
        """Resolve ``(PostTarget, session_key, generation)`` for the calling session, or ``None``.

        Reads the bound session context on THIS thread (a hook's own context) — the same source
        ``ctx.post_message`` uses. The adapter's one-shot post-delivery slot (used by run_goals)
        delivers a message AFTER the reply, so a follow-up cannot overtake the reply.
        """
        try:
            import importlib

            # Private seam (same one run_goals uses): load via importlib so the plugin's
            # public-API validator stays clean; guarded — any failure falls back to direct post.
            _sc = importlib.import_module("gateway.session_context")
            _gwpm = importlib.import_module("gateway.plugin_messages")
            _gwrun = importlib.import_module("gateway.run")

            session_key = _sc.bound_session_key()
            runner = getattr(_gwrun, "_gateway_runner_ref")()
            if not session_key or runner is None:
                return None
            manager = getattr(self.ctx, "_manager", None)
            target, _refusal = _gwpm.resolve(
                runner,
                session_key=session_key,
                route=_gwpm.bound_route(),
                plugin_home=getattr(manager, "home_path", None),
                plugin_id=self.ctx.plugin_id,
            )
            adapter = getattr(target, "adapter", None)
            if target is None or adapter is None:
                return None
            active = getattr(adapter, "_active_sessions", {}).get(session_key)
            generation = getattr(active, "_hermes_run_generation", None) if active is not None else None
            return (target, session_key, generation)
        except Exception:
            return None

    def _register_post_delivery(self, turn_state: _TurnState, fut: Any, delivery: tuple[Any, str, Any]) -> None:
        """Deliver the correction from the adapter's post-delivery slot (fires after the reply)."""
        target, session_key, generation = delivery
        plugin_id = self.ctx.plugin_id
        log = logging.getLogger(LOGGER_NAME)

        async def _deliver() -> None:
            # Fires right after the reply is delivered: measure time-to-correct from HERE, so the
            # marker reflects the reply→correction gap, not the whole turn's generation time.
            t_delivered = time.monotonic()
            try:
                patched = await asyncio.wait_for(asyncio.wrap_future(fut), timeout=POST_DELIVERY_WAIT_S)
            except Exception:
                return
            if not patched:
                return
            # Shown "time to correct" = the reflector model's own latency for the corrected answer
            # (patch_outcome.iter_ms). Fall back to the reply→correction gap if unavailable.
            reflector_ms = int(getattr(turn_state, "last_reflector_ms", 0) or 0)
            shown_ms = reflector_ms if reflector_ms > 0 else max(0, int((time.monotonic() - t_delivered) * 1000))
            corrected = self._choose_correction(turn_state, patched)
            text = self._correction_text(turn_state, corrected, elapsed_ms=shown_ms)
            if not text:
                return
            try:
                import importlib

                _gwpm = importlib.import_module("gateway.plugin_messages")
                result = await _gwpm.post(target, text, plugin_id=plugin_id)
                if result.get("ok"):
                    log.info(
                        "hermes_reflexion: event=async_edit_followup platform=%s via=post_delivery message_id=%s reflector_ms=%s",
                        turn_state.platform,
                        result.get("message_id"),
                        shown_ms,
                    )
                else:
                    log.warning("hermes_reflexion: event=async_edit_followup_error error=%s", result.get("error"))
            except Exception as exc:
                log.warning("hermes_reflexion: event=async_edit_followup_error error_type=%s", type(exc).__name__)

        try:
            target.adapter.register_post_delivery_callback(session_key, _deliver, generation=generation)
        except Exception as exc:
            log.warning("hermes_reflexion: event=async_edit_register_error error_type=%s", type(exc).__name__)

    def _maybe_post_correction(self, turn_state: _TurnState, corrected_text: str) -> None:
        """async_edit fallback: post the follow-up directly via ``ctx.post_message``.

        Used only when no post-delivery channel is available; may land before the reply.
        """
        corrected = self._choose_correction(turn_state, corrected_text)
        text = self._correction_text(
            turn_state, corrected, elapsed_ms=int(getattr(turn_state, "last_reflector_ms", 0) or 0) or None
        )
        if not text:
            return
        post = getattr(self.ctx, "post_message", None)
        if not callable(post):
            return
        try:
            cfg = turn_state.cached_cfg.cfg
            delay_ms = int(getattr(cfg, "correction_followup_delay_ms", 0) or 0)
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
            post(text)
            logging.getLogger(LOGGER_NAME).info(
                "hermes_reflexion: event=async_edit_followup platform=%s via=direct", turn_state.platform
            )
        except Exception as exc:  # never let a follow-up failure affect the turn
            logging.getLogger(LOGGER_NAME).warning(
                "hermes_reflexion: event=async_edit_followup_error error_type=%s", type(exc).__name__
            )

    # ------------------------------------------------------------------
    # Exact 8 Narrow Lifecycle Hook Callbacks (Plan §8.1 — NO **kwargs)
    # ------------------------------------------------------------------

    def on_pre_llm_call(
        self,
        *,
        session_id: str = "",
        task_id: str = "",
        turn_id: str = "",
        user_message: Any = "",
        model: str = "",
        platform: str = "",
    ) -> dict[str, str] | None:
        """1. Prologue hook: create scoped ``_TurnState`` and inject ``<reflexion-memory>`` sidecar."""
        t0_ns = time.perf_counter_ns()
        data_dir = self._data_dir()
        scope = _scope_key(data_dir)
        cached_cfg = self._cfg_cache.get(self.ctx, data_dir)
        cfg = cached_cfg.cfg
        self._check_stream_mode_drift(data_dir, cfg)

        fork_origin = self._safe_fork_origin()
        in_child = self._safe_in_delegated_child()
        if bool(fork_origin) or (in_child and not cfg.evaluate_subagents):
            return None

        clean_sess = (session_id or "").strip()
        clean_turn = (turn_id or "").strip()
        clean_task = (task_id or "").strip()
        clean_plat = (platform or "").strip() or "cli"
        clean_model = (model or "").strip()

        user_text, constraints = normalize_user_message(user_message)
        turn_key = self._make_turn_key(
            scope,
            turn_id=clean_turn,
            session_id=clean_sess,
            task_id=clean_task,
        )
        new_state = _TurnState(
            scope_key=scope,
            data_dir=data_dir,
            turn_key=turn_key,
            turn_id=clean_turn,
            session_id=clean_sess,
            task_id=clean_task,
            platform=clean_plat,
            model=clean_model,
            user_text=user_text,
            constraints=constraints,
            cached_cfg=cached_cfg,
            fork_origin=fork_origin,
            in_delegated_child=in_child,
        )

        evicted_unsettled = self._register_turn(new_state)
        if evicted_unsettled:
            self._settle_aborted_turns(evicted_unsettled)

        mem_block = ""
        if cfg.memory_window_omega > 0:
            try:
                mem_block = EpisodicMemoryStore(data_dir / EPISODIC_MEMORY_FILENAME).render_for_turn(
                    session_id=clean_sess,
                    platform=clean_plat,
                    omega=cfg.memory_window_omega,
                    ttl_hours=cfg.memory_ttl_hours,
                    cross_session=cfg.cross_session_memory,
                )
            except Exception as exc:
                self._telemetry(data_dir).log_warning_once(
                    key=f"memory_read:{type(exc).__name__}",
                    event="episodic_memory_error",
                    code="EPISODIC_READ_FAILED",
                    error_type=type(exc).__name__,
                )

        elapsed_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
        with new_state.lock:
            new_state.plugin_overhead_ms += elapsed_ms

        return {"context": mem_block} if mem_block else None

    def on_post_tool_call(
        self,
        *,
        tool_name: str = "",
        args: dict[str, Any] | None = None,
        result: Any = "",
        task_id: str = "",
        session_id: str = "",
        turn_id: str = "",
        duration_ms: int = 0,
        status: str | None = None,
        error_type: str | None = None,
    ) -> None:
        """2. Tool observer hook: capture redacted evidence into ``_TurnState.ledger`` (0 config RPCs)."""
        t0_ns = time.perf_counter_ns()
        if bool(self._safe_fork_origin()):
            return

        data_dir = self._data_dir()
        scope = _scope_key(data_dir)
        turn_state = self._lookup_turn(
            scope,
            turn_id=turn_id,
            session_id=session_id,
            task_id=task_id,
        )
        if turn_state is None:
            cached_cfg = self._cfg_cache.get(self.ctx, data_dir)
            if self._safe_in_delegated_child() and not cached_cfg.cfg.evaluate_subagents:
                return
            clean_sess = (session_id or "").strip()
            clean_turn = (turn_id or "").strip()
            clean_task = (task_id or "").strip()
            turn_key = self._make_turn_key(
                scope,
                turn_id=clean_turn,
                session_id=clean_sess,
                task_id=clean_task,
            )
            turn_state = _TurnState(
                scope_key=scope,
                data_dir=data_dir,
                turn_key=turn_key,
                turn_id=clean_turn,
                session_id=clean_sess,
                task_id=clean_task,
                platform="cli",
                model="",
                user_text="",
                constraints=PromptConstraints(),
                cached_cfg=cached_cfg,
            )
            evicted = self._register_turn(turn_state)
            if evicted:
                self._settle_aborted_turns(evicted)

        with turn_state.lock:
            turn_state.ledger.record_tool_call(
                tool_name,
                args=args,
                result=result,
                status=status,
                error_type=error_type,
                duration_ms=duration_ms,
            )
            turn_state.plugin_overhead_ms += (time.perf_counter_ns() - t0_ns) / 1_000_000.0
        return

    def on_post_api_request(
        self,
        *,
        session_id: str = "",
        task_id: str = "",
        turn_id: str = "",
        usage: dict[str, Any] | None = None,
        model: str = "",
    ) -> None:
        """3. API observer hook: record turn API call & token counts (0 config RPCs)."""
        if bool(self._safe_fork_origin()):
            return
        data_dir = self._data_dir()
        scope = _scope_key(data_dir)
        turn_state = self._lookup_turn(
            scope,
            turn_id=turn_id,
            session_id=session_id,
            task_id=task_id,
        )
        if turn_state is None:
            return

        u_map = usage if isinstance(usage, Mapping) else {}
        in_tok = _safe_nonneg_int(u_map.get("prompt_tokens") or u_map.get("input_tokens"))
        out_tok = _safe_nonneg_int(u_map.get("output_tokens") or u_map.get("completion_tokens"))
        with turn_state.lock:
            turn_state.api_calls += 1
            turn_state.input_tokens += in_tok
            turn_state.output_tokens += out_tok
            if model and not turn_state.model:
                turn_state.model = str(model).strip()
        return

    def on_pre_verify(
        self,
        *,
        session_id: str = "",
        platform: str = "",
        model: str = "",
        coding: bool = False,
        attempt: int = 0,
        final_response: str = "",
    ) -> dict[str, str] | None:
        """4. In-turn stop gate: nudge Actor once on unresolved test/tool error (P1-D, P2-2)."""
        t0_ns = time.perf_counter_ns()
        clean_sess = (session_id or "").strip()
        if not clean_sess or attempt != 0:
            return None
        if not (bool(coding) or self.registered_hold_stream):
            return None
        if bool(self._safe_fork_origin()):
            return None

        data_dir = self._data_dir()
        scope = _scope_key(data_dir)
        turn_state = self._lookup_turn_by_session(scope, clean_sess)
        if turn_state is None:
            return None

        cfg = turn_state.cached_cfg.cfg
        if self._safe_in_delegated_child() and not cfg.evaluate_subagents:
            return None
        if not cfg.enable_in_turn_pre_verify or cfg.stream_mode not in ("reconcile", "hold"):
            return None

        with turn_state.lock:
            if platform and (not turn_state.platform or turn_state.platform == "cli"):
                turn_state.platform = str(platform).strip()
            if model and not turn_state.model:
                turn_state.model = str(model).strip()
            ledger_snap = turn_state.ledger.snapshot()
            constraints = turn_state.constraints

        fenced = strip_reflexion_echo_tags(final_response or "")
        tier1 = evaluate_tier1(
            fenced_response=fenced,
            constraints=constraints,
            ledger=ledger_snap,
        )
        has_test_failure = ledger_snap.has_unresolved_test_failure()
        has_unresolved_signal = bool(ledger_snap.unresolved_errors()) and bool(tier1.risk_signals)
        if not (has_test_failure or has_unresolved_signal):
            return None

        issues = tier1.risk_signals if tier1.risk_signals else tier1.hard_flags
        nudge_message = build_pre_verify_nudge(issues=issues, ledger=ledger_snap)
        elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 3)

        with turn_state.lock:
            turn_state.pre_verify_nudged = True
            turn_state.iter_ms.append(max(0.01, elapsed_ms))
            turn_state.plugin_overhead_ms += elapsed_ms

        return {"action": "continue", "message": nudge_message}

    def on_transform_llm_output(
        self,
        *,
        response_text: str = "",
        session_id: str = "",
        model: str = "",
        platform: str = "",
        turn_id: str = "",
    ) -> str | None:
        """5. Primary pre-persistence verification & remediation seam (Plan §4, §5)."""
        t0_ns = time.perf_counter_ns()
        raw_response = response_text if isinstance(response_text, str) else str(response_text or "")
        # Always fence echoed <reflexion-memory> tags FIRST before any gate (P1-4).
        fenced_response = strip_reflexion_echo_tags(raw_response)

        try:
            data_dir = self._data_dir()
            scope = _scope_key(data_dir)
            fork_origin = self._safe_fork_origin()
            in_child = self._safe_in_delegated_child()

            # Detached forks / excluded subagents must never touch parent session _TurnState.
            if bool(fork_origin):
                cached_cfg = self._cfg_cache.get(self.ctx, data_dir)
                self._check_stream_mode_drift(data_dir, cached_cfg.cfg)
                eff_plat = (platform or "cli").strip() or "cli"
                ephemeral = _TurnState(
                    scope_key=scope,
                    data_dir=data_dir,
                    turn_key=(scope, (turn_id or "").strip() or "fork"),
                    turn_id=(turn_id or "").strip(),
                    session_id=(session_id or "").strip(),
                    task_id="",
                    platform=eff_plat,
                    model=(model or "").strip(),
                    user_text="",
                    constraints=PromptConstraints(),
                    cached_cfg=cached_cfg,
                    fork_origin=fork_origin,
                    in_delegated_child=in_child,
                )
                elapsed_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
                self._settle_turn(
                    ephemeral,
                    outcome=OUTCOME_SKIPPED,
                    reason_codes=(SKIP_INTERNAL_FORK,),
                    total_ms=elapsed_ms,
                    evidence_items=0,
                )
                split_cap = self._resolve_split_cap(cached_cfg, eff_plat)
                split_blocked = (
                    split_cap is not None and max(len(raw_response), len(fenced_response)) > split_cap
                )
                return fail_open_return(self.ctx, raw_response, fenced_response, split_blocked=split_blocked)

            turn_state = self._lookup_turn(scope, turn_id=turn_id, session_id=session_id)
            if turn_state is None:
                cached_cfg = self._cfg_cache.get(self.ctx, data_dir)
                self._check_stream_mode_drift(data_dir, cached_cfg.cfg)
                eff_plat = (platform or "cli").strip() or "cli"
                clean_sess = (session_id or "").strip()
                clean_turn = (turn_id or "").strip()
                if in_child and not cached_cfg.cfg.evaluate_subagents:
                    ephemeral_child = _TurnState(
                        scope_key=scope,
                        data_dir=data_dir,
                        turn_key=(scope, clean_turn or "subagent"),
                        turn_id=clean_turn,
                        session_id=clean_sess,
                        task_id="",
                        platform=eff_plat,
                        model=(model or "").strip(),
                        user_text="",
                        constraints=PromptConstraints(),
                        cached_cfg=cached_cfg,
                        fork_origin="",
                        in_delegated_child=True,
                    )
                    elapsed_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
                    self._settle_turn(
                        ephemeral_child,
                        outcome=OUTCOME_SKIPPED,
                        reason_codes=(SKIP_INTERNAL_FORK,),
                        total_ms=elapsed_ms,
                        evidence_items=0,
                    )
                    split_cap = self._resolve_split_cap(cached_cfg, eff_plat)
                    split_blocked = (
                        split_cap is not None and max(len(raw_response), len(fenced_response)) > split_cap
                    )
                    return fail_open_return(
                        self.ctx, raw_response, fenced_response, split_blocked=split_blocked
                    )

                turn_key = self._make_turn_key(scope, turn_id=clean_turn, session_id=clean_sess)
                turn_state = _TurnState(
                    scope_key=scope,
                    data_dir=data_dir,
                    turn_key=turn_key,
                    turn_id=clean_turn,
                    session_id=clean_sess,
                    task_id="",
                    platform=eff_plat,
                    model=(model or "").strip(),
                    user_text="",
                    constraints=PromptConstraints(),
                    cached_cfg=cached_cfg,
                    fork_origin="",
                    in_delegated_child=in_child,
                )
                evicted = self._register_turn(turn_state)
                if evicted:
                    self._settle_aborted_turns(evicted)

            cached_cfg = turn_state.cached_cfg
            cfg = cached_cfg.cfg
            with turn_state.lock:
                if platform and platform.strip():
                    turn_state.platform = platform.strip()
                elif not turn_state.platform:
                    turn_state.platform = "cli"
                if model and not turn_state.model:
                    turn_state.model = model.strip()
                if session_id and not turn_state.session_id:
                    turn_state.session_id = session_id.strip()
                eff_platform = turn_state.platform
                already_settled = turn_state.settled

            split_cap = self._resolve_split_cap(cached_cfg, eff_platform)
            pre_split_blocked = (
                split_cap is not None and max(len(raw_response), len(fenced_response)) > split_cap
            )

            if already_settled:
                return fail_open_return(
                    self.ctx, raw_response, fenced_response, split_blocked=pre_split_blocked
                )

            # async_audit / async_edit: retain unsettled _TurnState for on_post_llm_call background handoff.
            if cfg.stream_mode in ("async_audit", "async_edit"):
                elapsed_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
                with turn_state.lock:
                    turn_state.fenced_response = fenced_response
                    turn_state.plugin_overhead_ms += elapsed_ms
                return fail_open_return(
                    self.ctx, raw_response, fenced_response, split_blocked=pre_split_blocked
                )

            with turn_state.lock:
                ledger_snap = turn_state.ledger.snapshot()
                user_text = turn_state.user_text
                constraints = turn_state.constraints
                pre_verify_nudged = turn_state.pre_verify_nudged
                prior_iter_ms = tuple(turn_state.iter_ms)
                prior_overhead_ms = turn_state.plugin_overhead_ms

            patched_text = self._run_verification_pipeline(
                turn_state=turn_state,
                fenced_response=fenced_response,
                user_text=user_text,
                constraints=constraints,
                ledger_snap=ledger_snap,
                prior_iter_ms=prior_iter_ms,
                prior_overhead_ms=prior_overhead_ms,
                pre_verify_nudged=pre_verify_nudged,
                fork_origin=fork_origin,
                in_delegated_child=in_child,
                force_reflection_only=False,
                split_cap=split_cap,
                pre_split_blocked=pre_split_blocked,
                t0_ns=t0_ns,
                ctx_for_redact=self.ctx,
            )
            turn_state.clear_foreground()

            if patched_text is not None:
                return patched_text
            return fail_open_return(
                self.ctx, raw_response, fenced_response, split_blocked=pre_split_blocked
            )
        except Exception as exc:
            # Fail open on any unexpected exception so hold_stream never withholds user replies.
            try:
                self._telemetry(self._data_dir()).log_warning_once(
                    key=f"transform_fail_open:{type(exc).__name__}",
                    event="transform_fail_open",
                    code="TRANSFORM_EXCEPTION_FAIL_OPEN",
                    error_type=type(exc).__name__,
                )
            except Exception:
                pass
            return None

    def on_post_llm_call(
        self,
        *,
        session_id: str = "",
        task_id: str = "",
        turn_id: str = "",
        user_message: Any = "",
        assistant_response: str = "",
        model: str = "",
        platform: str = "",
    ) -> None:
        """6. Post-turn hook: dispatch pre-redacted ``async_audit`` jobs or clean up foreground state."""
        t0_ns = time.perf_counter_ns()
        if bool(self._safe_fork_origin()):
            return

        data_dir = self._data_dir()
        scope = _scope_key(data_dir)
        in_child = self._safe_in_delegated_child()

        turn_state = self._pop_turn(
            scope,
            turn_id=turn_id,
            session_id=session_id,
            task_id=task_id,
        )
        if turn_state is None:
            cached_cfg = self._cfg_cache.get(self.ctx, data_dir)
            self._check_stream_mode_drift(data_dir, cached_cfg.cfg)
            if in_child and not cached_cfg.cfg.evaluate_subagents:
                return
            clean_sess = (session_id or "").strip()
            clean_turn = (turn_id or "").strip()
            clean_task = (task_id or "").strip()
            user_text, constraints = normalize_user_message(user_message)
            turn_state = _TurnState(
                scope_key=scope,
                data_dir=data_dir,
                turn_key=self._make_turn_key(
                    scope, turn_id=clean_turn, session_id=clean_sess, task_id=clean_task
                ),
                turn_id=clean_turn,
                session_id=clean_sess,
                task_id=clean_task,
                platform=(platform or "").strip() or "cli",
                model=(model or "").strip(),
                user_text=user_text,
                constraints=constraints,
                cached_cfg=cached_cfg,
                in_delegated_child=in_child,
            )

        with turn_state.lock:
            if platform and platform.strip():
                turn_state.platform = platform.strip()
            if model and not turn_state.model:
                turn_state.model = model.strip()
            if not turn_state.user_text and user_message:
                norm_text, norm_constraints = normalize_user_message(user_message)
                turn_state.user_text = norm_text
                turn_state.constraints = norm_constraints
            already_committed = turn_state.kpi_committed or turn_state.async_dispatched
            saved_fenced = turn_state.fenced_response
            user_text = turn_state.user_text
            constraints = turn_state.constraints
            ledger_snap = turn_state.ledger.snapshot()
            prior_overhead_ms = turn_state.plugin_overhead_ms

        turn_state.clear_foreground()
        if already_committed:
            return

        cfg = turn_state.cached_cfg.cfg
        raw_resp = (
            assistant_response
            if isinstance(assistant_response, str) and assistant_response
            else saved_fenced
        )
        fenced_resp = strip_reflexion_echo_tags(raw_resp or "")

        # Fast synchronous Tier-0 skip before any RPC or thread-pool submission.
        t0_decision = evaluate_tier0(
            fenced_response=fenced_resp,
            constraints=constraints,
            ledger=ledger_snap,
            cfg=cfg,
            fork_origin="",
            in_delegated_child=in_child,
            pre_verify_nudged=turn_state.pre_verify_nudged,
        )
        if not t0_decision.eligible:
            total_ms = prior_overhead_ms + (time.perf_counter_ns() - t0_ns) / 1_000_000.0
            self._settle_turn(
                turn_state,
                outcome=OUTCOME_SKIPPED,
                reason_codes=(t0_decision.skip_code or SKIP_ABORTED_OR_EMPTY,),
                total_ms=total_ms,
                evidence_items=ledger_snap.tool_call_count,
            )
            return

        if cfg.stream_mode in ("async_audit", "async_edit"):
            # Pre-redact all prompt surfaces while the hook RPC context is active (P1-A, P1-3).
            scrubbed_user = bridge_redact(self.ctx, user_text, force=True)
            scrubbed_resp = bridge_redact(self.ctx, fenced_resp, force=True)
            for item in ledger_snap._items:
                if item.redacted_excerpt:
                    item.redacted_excerpt = bridge_redact(self.ctx, item.redacted_excerpt, force=True)
            hook_elapsed_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
            is_edit = cfg.stream_mode == "async_edit"
            self._submit_async_audit(
                turn_state=turn_state,
                scrubbed_user_text=scrubbed_user,
                constraints=constraints,
                scrubbed_ledger=ledger_snap,
                scrubbed_response=scrubbed_resp,
                prior_overhead_ms=prior_overhead_ms + hook_elapsed_ms,
                reflection_only=not is_edit,
                followup=is_edit,
            )
            return

        # Foreground fallback when transform_llm_output was bypassed (post-SQLite -> reflection-only).
        self._run_verification_pipeline(
            turn_state=turn_state,
            fenced_response=fenced_resp,
            user_text=user_text,
            constraints=constraints,
            ledger_snap=ledger_snap,
            prior_iter_ms=tuple(turn_state.iter_ms),
            prior_overhead_ms=prior_overhead_ms,
            pre_verify_nudged=turn_state.pre_verify_nudged,
            fork_origin="",
            in_delegated_child=in_child,
            force_reflection_only=True,
            split_cap=None,
            pre_split_blocked=False,
            t0_ns=t0_ns,
            ctx_for_redact=self.ctx,
        )
        return

    def on_session_end(
        self,
        *,
        session_id: str = "",
        task_id: str = "",
        turn_id: str = "",
        completed: bool = False,
        failed: bool = False,
        interrupted: bool = False,
    ) -> None:
        """7. Turn boundary cleanup: settle aborted/interrupted/vetoed turns once (P1-D)."""
        del completed, failed, interrupted
        if bool(self._safe_fork_origin()):
            return

        data_dir = self._data_dir()
        scope = _scope_key(data_dir)
        turn_state = self._pop_turn(
            scope,
            turn_id=turn_id,
            session_id=session_id,
            task_id=task_id,
        )
        if turn_state is not None and not turn_state.kpi_committed and not turn_state.async_dispatched:
            self._settle_aborted_turns([turn_state])
        return

    def on_session_finalize(
        self,
        *,
        session_id: str = "",
    ) -> None:
        """8. Session shutdown flush: drain ``async_audit`` futures up to 5s & log rollup (P1-3, P2-3)."""
        data_dir = self._data_dir()
        scope = _scope_key(data_dir)
        clean_sess = (session_id or "").strip()
        if clean_sess:
            leftover = self._pop_turn(scope, session_id=clean_sess)
            if leftover is not None and not leftover.kpi_committed and not leftover.async_dispatched:
                self._settle_aborted_turns([leftover])

        cached_cfg = self._cfg_cache.get(self.ctx, data_dir)
        cfg = cached_cfg.cfg
        drain_timeout_s = min(cfg.total_budget_ms, ASYNC_AUDIT_FINALIZE_CAP_MS) / 1000.0

        with self._async_lock:
            pending_futures = list(self._async_futures)

        if pending_futures:
            concurrent.futures.wait(pending_futures, timeout=max(MIN_DIRECT_WAIT_TIMEOUT_S, drain_timeout_s))

        try:
            self._telemetry(data_dir).log_session_finalize_rollup(rolling_window=cfg.rolling_window)
        except Exception:
            pass

    def close(self) -> None:
        """Unload callback registered via ``ctx.on_unload`` to release background workers."""
        with self._async_lock:
            self._closed = True
            executor = self._async_executor
            self._async_executor = None
            self._async_futures.clear()
            self._async_pending_count = 0
        if executor is not None:
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass

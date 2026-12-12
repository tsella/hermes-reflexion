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

import concurrent.futures
import contextlib
import contextvars
import logging
import os
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

try:
    from . import async_delivery as _ad
    from . import config as _cfg_mod
    from . import constants as _c
    from . import episodic_memory as _em
    from . import evidence as _ev
    from . import llm_parse as _lp
    from . import reflector as _ref
    from . import telemetry as _tel
    from . import verifier as _ver
except ImportError:
    import async_delivery as _ad  # type: ignore[no-redef]
    import config as _cfg_mod  # type: ignore[no-redef]
    import constants as _c  # type: ignore[no-redef]
    import episodic_memory as _em  # type: ignore[no-redef]
    import evidence as _ev  # type: ignore[no-redef]
    import llm_parse as _lp  # type: ignore[no-redef]
    import reflector as _ref  # type: ignore[no-redef]
    import telemetry as _tel  # type: ignore[no-redef]
    import verifier as _ver  # type: ignore[no-redef]

POST_DELIVERY_INFLIGHT_GRACE_S = _ad.POST_DELIVERY_INFLIGHT_GRACE_S
POST_DELIVERY_WAIT_S = _ad.POST_DELIVERY_WAIT_S
AsyncFollowupTicket = _ad.AsyncFollowupTicket
apply_correction_sync = _ad.apply_correction_sync
capture_bound_session_key = _ad.capture_bound_session_key
choose_correction = _ad.choose_correction
complete_post_delivery_patch = _ad.complete_post_delivery_patch
dispatch_direct_correction = _ad.dispatch_direct_correction
format_correction_followup = _ad.format_correction_followup
format_correction_marker = _ad.format_correction_marker
has_live_inprocess_gateway = _ad.has_live_inprocess_gateway
is_host_isolated_context = _ad.is_host_isolated_context
post_correction_sync = _ad.post_correction_sync
register_post_delivery = _ad.register_post_delivery
resolve_post_delivery = _ad.resolve_post_delivery
strip_correction_marker = _ad.strip_correction_marker
supports_host_isolated_edit = _ad.supports_host_isolated_edit
supports_persist_rewrite = _ad.supports_persist_rewrite
CachedProfileConfig = _cfg_mod.CachedProfileConfig
ProfileConfigCache = _cfg_mod.ProfileConfigCache
ReflexionConfig = _cfg_mod.ReflexionConfig
_as_bool = _cfg_mod._as_bool
EpisodicMemoryStore = _em.EpisodicMemoryStore
EvidenceLedger = _ev.EvidenceLedger
PromptConstraints = _ev.PromptConstraints
bridge_redact = _ev.bridge_redact
normalize_user_message = _ev.normalize_user_message
normalize_user_message_with_grounding = _ev.normalize_user_message_with_grounding
_extract_llm_total_tokens = _lp._extract_llm_total_tokens
_normalize_structured_payload = _lp._normalize_structured_payload
_recover_or_classify_structured_output = _lp._recover_or_classify_structured_output
call_with_supported_kwargs = _lp.call_with_supported_kwargs
build_pre_verify_nudge = _ref.build_pre_verify_nudge
run_reflector_and_gate = _ref.run_reflector_and_gate
TelemetryManager = _tel.TelemetryManager
TurnSettlement = _tel.TurnSettlement
hash_turn_ref = _tel.hash_turn_ref
evaluate_tier0 = _ver.evaluate_tier0
evaluate_tier1 = _ver.evaluate_tier1
fail_open_return = _ver.fail_open_return
run_tier2_verifier = _ver.run_tier2_verifier
strip_reflexion_echo_tags = _ver.strip_reflexion_echo_tags

# Allowlisted public Hermes helper in plugin_api.json (gateway.session_context:get_session_env)
try:
    from gateway.session_context import get_session_env as _gw_get_session_env
except Exception:  # pragma: no cover - standalone execution outside Hermes environment
    _gw_get_session_env = None  # type: ignore[assignment]

__all__ = [
    "POST_DELIVERY_WAIT_S",
    "ReflexionRuntime",
    "_recover_or_classify_structured_output",
    "call_with_supported_kwargs",
    "effective_stream_mode",
    "strip_correction_marker",
]

# Re-exposed at module level so trust-gate integration tests can override task keys cleanly.
AUX_TASK_VERIFIER: str = _c.AUX_TASK_VERIFIER
AUX_TASK_REFLECTOR: str = _c.AUX_TASK_REFLECTOR

# Tokenized runtime operational limits & static telemetry codes
ASYNC_AUDIT_MAX_WORKERS: Final[int] = 2
ASYNC_AUDIT_MAX_PENDING: Final[int] = 32
ASYNC_FINALIZE_MIN_WAIT_S: Final[float] = 5.0
CLOSE_DRAIN_TIMEOUT_S: Final[float] = 0.5
MAX_CACHED_TELEMETRY_SCOPES: Final[int] = 64
MAX_TRACKED_SESSIONS: Final[int] = 512
MIN_DIRECT_WAIT_TIMEOUT_S: Final[float] = 0.05
CIRCUIT_OPEN_CODE: Final[str] = "LLM_TIMEOUT_CIRCUIT_OPEN"
SKIP_ASYNC_QUEUE_SATURATED: Final[str] = "SKIP_ASYNC_QUEUE_SATURATED"
SINGLE_QUERY_ENV_VAR: Final[str] = "HERMES_SINGLE_QUERY_SESSION"
EPISODIC_MEMORY_FILENAME: Final[str] = "episodic_memory.json"


def _scope_key(data_dir: Path) -> str:
    return str(Path(data_dir).resolve(strict=False))


def effective_stream_mode(
    ctx: Any,
    cfg: ReflexionConfig,
    *,
    platform: str = "",
    session_source: str = "",
) -> str:
    """Resolve the per-turn effective stream mode, degrading gateway-less ``async_edit`` to ``reconcile``."""
    mode = cfg.stream_mode
    if mode != "async_edit":
        return mode

    plat = (platform or "").strip().lower()
    if plat in _c.NON_DELIVERABLE_PLATFORMS:
        return "async_edit"

    src = (session_source or "").strip().lower()
    if not src and ctx is not None:
        src_fn = getattr(ctx, "session_source", None)
        if callable(src_fn):
            with contextlib.suppress(Exception):
                src = str(src_fn() or "").strip().lower()
    if src == "oneshot":
        return "reconcile"

    if os.environ.get(SINGLE_QUERY_ENV_VAR, "").strip() == "1":
        return "reconcile"
    if _gw_get_session_env is not None:
        with contextlib.suppress(Exception):
            if str(_gw_get_session_env(SINGLE_QUERY_ENV_VAR, "") or "").strip() == "1":
                return "reconcile"

    if getattr(getattr(ctx, "_manager", None), "_cli_ref", None) is not None:
        return "reconcile"

    if (
        ctx is not None
        and type(ctx).__module__.startswith("hermes_cli.")
        and not is_host_isolated_context(ctx)
        and not has_live_inprocess_gateway()
    ):
        return "reconcile"

    return "async_edit"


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
    pre_verify_nudged: bool = False
    iter_ms: list[float] = field(default_factory=list)
    plugin_overhead_ms: float = 0.0
    fenced_response: str = ""
    effective_stream_mode: str = ""
    aborted: bool = False
    settled: bool = False
    kpi_committed: bool = False
    async_dispatched: bool = False
    last_reason_codes: tuple[str, ...] = ()
    last_reflector_ms: float = 0.0
    last_corrections: tuple[str, ...] = ()

    def needs_settlement(self) -> bool:
        """Return True when neither foreground settlement nor async dispatch has claimed this turn."""
        with self.lock:
            return not self.kpi_committed and not self.async_dispatched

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
        self._cfg_cache = ProfileConfigCache(ttl_seconds=_c.CONFIG_CACHE_TTL_SECONDS)
        self._turn_ref_salt: str = secrets.token_hex(16)

        # Leaf lock guarding _turns, _session_to_turn, and _latest_session_turn ONLY
        # (never held across path_lock/ctx/LLM).
        self._turns_lock = threading.Lock()
        self._turns: dict[tuple[str, str], _TurnState] = {}
        self._session_to_turn: dict[tuple[str, str], tuple[str, str]] = {}
        self._latest_session_turn: OrderedDict[tuple[str, str], str] = OrderedDict()

        # Per-profile TelemetryManager cache (preserves warn-once keys per profile).
        self._telemetry_lock = threading.Lock()
        self._telemetry_by_scope: dict[str, TelemetryManager] = {}

        # Bounded wall-clock LLM worker semaphore & per-profile circuit breaker (P0-1).
        self._inflight_llm_sem = threading.BoundedSemaphore(_c.MAX_INFLIGHT_LLM_WORKERS)
        self._circuit_lock = threading.Lock()
        self._circuits: dict[str, _CircuitState] = {}

        # Bounded async_audit / async_edit worker pool & deferred follow-up tickets (P1-3).
        self._async_lock = threading.Lock()
        self._async_executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._async_futures: dict[concurrent.futures.Future[Any], _TurnState] = {}
        self._pending_tickets: dict[AsyncFollowupTicket, None] = {}
        self._async_pending_count: int = 0
        self._closed: bool = False

    # ------------------------------------------------------------------
    # Profile-Safe Context & Config Helpers
    # ------------------------------------------------------------------

    def _is_closed(self) -> bool:
        with self._async_lock:
            return self._closed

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
        raw_mode = getattr(cfg, "stream_mode", "")
        safe_mode = raw_mode if raw_mode in _c.STREAM_MODES else "unknown"
        logging.getLogger(_c.LOGGER_NAME).info(
            "event=plugin_startup version=%s stream_mode=%s hold_stream=%s",
            _c.PLUGIN_VERSION,
            safe_mode,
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

    def _resolve_turn_stream_mode(self, cfg: ReflexionConfig, platform: str) -> str:
        return effective_stream_mode(
            self.ctx,
            cfg,
            platform=platform,
            session_source=self._safe_session_source(),
        )

    def _record_latest_session_turn(self, scope: str, session_id: str, turn_id: str) -> None:
        clean_sess = (session_id or "").strip()
        clean_turn = (turn_id or "").strip()
        if not clean_sess or not clean_turn:
            return
        sess_key = (scope, clean_sess)
        with self._turns_lock:
            self._latest_session_turn.pop(sess_key, None)
            self._latest_session_turn[sess_key] = clean_turn
            while len(self._latest_session_turn) > MAX_TRACKED_SESSIONS:
                self._latest_session_turn.popitem(last=False)

    def _is_newer_turn_started(self, turn_state: _TurnState) -> bool:
        clean_sess = (turn_state.session_id or "").strip()
        if not clean_sess:
            return False
        with self._turns_lock:
            latest = self._latest_session_turn.get((turn_state.scope_key, clean_sess))
        return latest not in (None, "", turn_state.turn_id)

    def _check_stream_mode_drift(self, data_dir: Path, cfg: ReflexionConfig) -> None:
        """Warn once if live ``stream_mode == 'hold'`` drifted from ``registered_hold_stream`` (P2-2)."""
        wants_hold = cfg.stream_mode == "hold"
        if wants_hold != self.registered_hold_stream:
            self._telemetry(data_dir).log_warning_once(
                key=f"stream_mode_drift:{cfg.stream_mode}:{self.registered_hold_stream}",
                event="config_drift",
                code=_c.STREAM_MODE_RELOAD_REQUIRED,
                configured_mode=cfg.stream_mode,
                registered_hold=self.registered_hold_stream,
            )

    def _resolve_split_cap(self, cached_cfg: CachedProfileConfig, platform: str) -> int | None:
        """Compute single-bubble safe edit character cap when gateway streaming is active (P0-5, P1-B)."""
        if self.registered_hold_stream:
            return None
        plat = (platform or "").strip().lower()
        cap = _c.SAFE_RECONCILE_EDIT_CHARS.get(plat)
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
            with contextlib.suppress(Exception):
                if str(_gw_get_session_env(SINGLE_QUERY_ENV_VAR, "") or "").strip() == "1":
                    return False
        display_cfg = cached_cfg.raw_host_cfg.get("display")
        return not (
            isinstance(display_cfg, Mapping)
            and "streaming" in display_cfg
            and not _as_bool(display_cfg.get("streaming"), True)
        )

    # ------------------------------------------------------------------
    # Turn Registry & Idempotent KPI Settlement (Leaf Locks Only)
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
        dropped: list[_TurnState] = []
        cutoff = now_mono - _c.TURN_STATE_TTL_SECONDS

        expired_keys = [k for k, st in self._turns.items() if st.created_mono < cutoff]
        for key in expired_keys:
            st = self._drop_turn_unlocked(key)
            if st is not None:
                dropped.append(st)

        max_allowed = max(1, _c.MAX_INFLIGHT_TURNS - max(0, reserve_slots))
        if len(self._turns) > max_allowed:
            overflow = len(self._turns) - max_allowed
            ordered = sorted(
                self._turns.items(),
                key=lambda kv: (0 if kv[1].kpi_committed else 1, kv[1].created_mono),
            )
            for key, _ in ordered[:overflow]:
                st = self._drop_turn_unlocked(key)
                if st is not None:
                    dropped.append(st)

        return dropped

    def _register_turn(self, state: _TurnState) -> list[_TurnState]:
        """Insert ``state`` into registry and return any prior unsettled turns to settle."""
        now_mono = time.monotonic()
        dropped: list[_TurnState] = []
        with self._turns_lock:
            if state.session_id:
                prev_key = self._session_to_turn.pop((state.scope_key, state.session_id), None)
                if prev_key is not None:
                    prev = self._drop_turn_unlocked(prev_key)
                    if prev is not None:
                        dropped.append(prev)

            existing = self._drop_turn_unlocked(state.turn_key)
            if existing is not None:
                dropped.append(existing)

            dropped.extend(self._evict_expired_and_cap_unlocked(now_mono, reserve_slots=1))

            self._turns[state.turn_key] = state
            if state.session_id:
                self._session_to_turn[(state.scope_key, state.session_id)] = state.turn_key

        return [st for st in dropped if st.needs_settlement()]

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
                    if found is not None and (
                        not clean_turn or not found.turn_id or found.turn_id == clean_turn
                    ):
                        return found
                if not clean_turn:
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
                turn_state.ledger.evidence_item_count
                if evidence_items is None
                else int(evidence_items)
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
                ev_count = stale.ledger.evidence_item_count
            self._settle_turn(
                stale,
                outcome=_c.OUTCOME_SKIPPED,
                reason_codes=(_c.SKIP_ABORTED_OR_EMPTY,),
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
                if strikes >= _c.CIRCUIT_BREAKER_STRIKE_THRESHOLD:
                    if state.open_until_mono <= now:
                        tripped_now = True
                    state.open_until_mono = now + _c.CIRCUIT_BREAKER_COOLDOWN_SECONDS

        if tripped_now:
            logging.getLogger(_c.LOGGER_NAME).warning(
                "event=circuit_trip code=%s strikes=%d cooldown_s=%.1f",
                CIRCUIT_OPEN_CODE,
                strikes,
                _c.CIRCUIT_BREAKER_COOLDOWN_SECONDS,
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
    ) -> _c.BoundedLlmResponse:
        """Execute ``ctx.llm.complete_structured`` under a hard plugin-owned wall-clock deadline."""
        resolved_dir = data_dir if data_dir is not None else self._data_dir()
        scope = _scope_key(resolved_dir)

        if stage_budget_ms <= 0:
            return _c.BoundedLlmResponse(
                ok=False,
                parsed=None,
                timed_out=True,
                error_type="StageBudgetExhausted",
                duration_ms=0.0,
                total_tokens=0,
                error_code=_c.ERR_LLM_BUDGET_EXHAUSTED,
            )

        if self._is_circuit_open(scope):
            return _c.BoundedLlmResponse(
                ok=False,
                parsed=None,
                timed_out=True,
                error_type="CircuitBreakerOpen",
                duration_ms=0.0,
                total_tokens=0,
                error_code=_c.ERR_LLM_CIRCUIT_OPEN,
            )

        llm_facade = getattr(self.ctx, "llm", None)
        complete_fn = getattr(llm_facade, "complete_structured", None) if llm_facade is not None else None
        if not callable(complete_fn):
            return _c.BoundedLlmResponse(
                ok=False,
                parsed=None,
                timed_out=False,
                error_type="LlmUnavailable",
                duration_ms=0.0,
                total_tokens=0,
                error_code=_c.ERR_LLM_UNAVAILABLE,
            )

        aux_task = AUX_TASK_VERIFIER if task_slot == "verifier" else AUX_TASK_REFLECTOR
        stage_timeout_s = max(MIN_DIRECT_WAIT_TIMEOUT_S, float(stage_budget_ms) / 1000.0)

        if not self._inflight_llm_sem.acquire(blocking=False):
            self._record_circuit_outcome(scope=scope, timed_out=True)
            return _c.BoundedLlmResponse(
                ok=False,
                parsed=None,
                timed_out=True,
                error_type="MaxInflightWorkersExceeded",
                duration_ms=0.0,
                total_tokens=0,
                error_code=_c.ERR_LLM_CIRCUIT_OPEN,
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
            return _c.BoundedLlmResponse(
                ok=False,
                parsed=None,
                timed_out=False,
                error_type=type(exc).__name__,
                duration_ms=elapsed_ms,
                total_tokens=0,
                error_code=_c.ERR_LLM_PROVIDER_ERROR,
            )

        completed = done_event.wait(timeout=stage_timeout_s)
        elapsed_ms = round((time.perf_counter_ns() - t0_ns) / 1_000_000.0, 3)

        if not completed or not done_event.is_set():
            self._record_circuit_outcome(scope=scope, timed_out=True)
            return _c.BoundedLlmResponse(
                ok=False,
                parsed=None,
                timed_out=True,
                error_type="WallClockTimeoutError",
                duration_ms=elapsed_ms,
                total_tokens=0,
                error_code=_c.ERR_LLM_DEADLINE_TIMEOUT,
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
                        return _c.BoundedLlmResponse(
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
                return _c.BoundedLlmResponse(
                    ok=False,
                    parsed=None,
                    timed_out=False,
                    error_type=type(exc).__name__,
                    duration_ms=elapsed_ms,
                    total_tokens=0,
                    error_code=_c.ERR_LLM_SCHEMA_INVALID,
                )

            classified = _c.classify_llm_exception(exc, duration_ms=elapsed_ms)
            self._record_circuit_outcome(scope=scope, timed_out=classified.timed_out)
            return classified

        raw_result = outcome_box.get("result")
        tokens = _extract_llm_total_tokens(raw_result)
        parsed_dict, raw_text, parse_error_code = _recover_or_classify_structured_output(
            raw_result,
            schema_name=schema_name,
        )
        self._record_circuit_outcome(scope=scope, timed_out=False)

        if parsed_dict is None:
            return _c.BoundedLlmResponse(
                ok=False,
                parsed=None,
                raw_text=raw_text,
                timed_out=False,
                error_type="StructuredParseError",
                duration_ms=elapsed_ms,
                total_tokens=tokens,
                error_code=parse_error_code or _c.ERR_LLM_JSON_INVALID,
            )

        return _c.BoundedLlmResponse(
            ok=True,
            parsed=parsed_dict,
            raw_text=raw_text,
            timed_out=False,
            error_type=None,
            duration_ms=elapsed_ms,
            total_tokens=tokens,
            error_code=None,
        )

    def _make_llm_runner(self, data_dir: Path) -> Callable[..., _c.BoundedLlmResponse]:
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
        ) -> _c.BoundedLlmResponse:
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
    # Shared Verification + Reflection Pipeline (Foreground & Async)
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
        is_background: bool = False,
        skip_tier0: bool = False,
        has_delivery_channel: bool = True,
        defer_patch_ticket: AsyncFollowupTicket | None = None,
    ) -> str | None:
        """Run Tier-0 -> Tier-1 -> Tier-2 -> M_sr & Monotonic Gate, settling turn once."""
        cached_cfg = turn_state.cached_cfg
        cfg = cached_cfg.cfg
        data_dir = turn_state.data_dir
        scope = turn_state.scope_key
        eff_platform = turn_state.platform or "cli"
        eff_session = turn_state.session_id
        with turn_state.lock:
            eff_mode = turn_state.effective_stream_mode or self._resolve_turn_stream_mode(
                cfg, eff_platform
            )
            turn_aborted = turn_state.aborted

        if not skip_tier0:
            t0_decision = evaluate_tier0(
                fenced_response=fenced_response,
                user_text=user_text,
                constraints=constraints,
                ledger=ledger_snap,
                cfg=cfg,
                fork_origin=fork_origin,
                in_delegated_child=in_delegated_child,
                pre_verify_nudged=pre_verify_nudged,
                platform=eff_platform,
            )
            if not t0_decision.eligible:
                total_ms = prior_overhead_ms + (time.perf_counter_ns() - t0_ns) / 1_000_000.0
                self._settle_turn(
                    turn_state,
                    outcome=_c.OUTCOME_SKIPPED,
                    reason_codes=(t0_decision.skip_code or _c.SKIP_NO_GROUNDING_SURFACE,),
                    total_ms=total_ms,
                    evidence_items=ledger_snap.evidence_item_count,
                )
                return None

        tier1 = evaluate_tier1(
            fenced_response=fenced_response,
            constraints=constraints,
            ledger=ledger_snap,
        )

        eff_reflector_timeout_ms = (
            cfg.async_reflector_timeout_ms
            if is_background or eff_mode in ("async_audit", "async_edit")
            else cfg.reflector_timeout_ms
        )
        if is_background:
            turn_budget_ms = min(
                _c.MAX_ASYNC_TOTAL_BUDGET_MS,
                max(
                    cfg.total_budget_ms,
                    cfg.verifier_timeout_ms
                    + eff_reflector_timeout_ms * cfg.max_reflexion_iterations
                    + 1000,
                ),
            )
        else:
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
                outcome=_c.OUTCOME_VERIFIER_TIMEOUT,
                reason_codes=verdict.reason_codes,
                tier1_ms=verdict.tier1_ms,
                verifier_ms=verdict.verifier_ms,
                iter_ms=prior_iter_ms,
                total_ms=total_ms,
                evidence_items=ledger_snap.evidence_item_count,
                aux_tokens=verdict.aux_tokens,
            )
            return None

        if verdict.llm_errored:
            total_ms = prior_overhead_ms + (time.perf_counter_ns() - t0_ns) / 1_000_000.0
            self._settle_turn(
                turn_state,
                outcome=_c.OUTCOME_VERIFIER_ERROR,
                reason_codes=verdict.reason_codes,
                tier1_ms=verdict.tier1_ms,
                verifier_ms=verdict.verifier_ms,
                iter_ms=prior_iter_ms,
                total_ms=total_ms,
                evidence_items=ledger_snap.evidence_item_count,
                aux_tokens=verdict.aux_tokens,
            )
            return None

        aux_timeouts = 1 if verdict.aux_stage_timeout else 0

        if not verdict.flagged:
            total_ms = prior_overhead_ms + (time.perf_counter_ns() - t0_ns) / 1_000_000.0
            if pre_verify_nudged:
                self._settle_turn(
                    turn_state,
                    outcome=_c.OUTCOME_PATCHED,
                    reason_codes=(_c.PRE_VERIFY_RETRY_RESOLVED,),
                    tier1_ms=verdict.tier1_ms,
                    verifier_ms=verdict.verifier_ms,
                    iter_ms=prior_iter_ms,
                    total_ms=total_ms,
                    evidence_items=ledger_snap.evidence_item_count,
                    aux_tokens=verdict.aux_tokens,
                    aux_stage_timeouts=aux_timeouts,
                )
            else:
                self._settle_turn(
                    turn_state,
                    outcome=_c.OUTCOME_CLEAN,
                    reason_codes=(),
                    tier1_ms=verdict.tier1_ms,
                    verifier_ms=verdict.verifier_ms,
                    iter_ms=prior_iter_ms,
                    total_ms=total_ms,
                    evidence_items=ledger_snap.evidence_item_count,
                    aux_tokens=verdict.aux_tokens,
                    aux_stage_timeouts=aux_timeouts,
                )
            return None

        reflection_only = False
        reflection_only_reason: str | None = None
        if force_reflection_only or eff_mode in ("observe_only", "async_audit"):
            reflection_only = True
        elif pre_split_blocked:
            reflection_only = True
            reflection_only_reason = _c.SPLIT_EDIT_GUARD
        elif eff_mode == "async_edit":
            with turn_state.lock:
                turn_aborted = turn_aborted or turn_state.aborted
            if turn_aborted:
                reflection_only = True
                reflection_only_reason = _c.ASYNC_FOLLOWUP_UNAVAILABLE
            elif is_host_isolated_context(self.ctx) and not supports_host_isolated_edit(self.ctx):
                self._telemetry(data_dir).log_warning_once(
                    key="async_edit_host_isolation",
                    event="async_edit_degraded",
                    code=_c.ASYNC_EDIT_HOST_ISOLATION_UNSUPPORTED,
                )
                reflection_only = True
                reflection_only_reason = _c.ASYNC_FOLLOWUP_UNAVAILABLE
            elif eff_platform.lower() in _c.NON_DELIVERABLE_PLATFORMS:
                reflection_only = True
                reflection_only_reason = _c.ASYNC_FOLLOWUP_NON_DELIVERABLE
            elif not any(iss.code in _c.HARD_CONTRADICTION_CODES for iss in verdict.issues):
                reflection_only = True
                reflection_only_reason = _c.ASYNC_FOLLOWUP_SOFT_ONLY
            elif not has_delivery_channel:
                reflection_only = True
                reflection_only_reason = _c.ASYNC_FOLLOWUP_UNAVAILABLE

        cli_append_note = (
            False
            if reflection_only
            else self._is_cli_append_note_mode(cached_cfg, eff_platform)
        )
        elapsed_after_verify_ms = int((time.perf_counter_ns() - t0_ns) / 1_000_000.0)
        remaining_budget_ms = max(0, turn_budget_ms - elapsed_after_verify_ms)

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

        with turn_state.lock:
            turn_state.last_reason_codes = tuple(patch_outcome.reason_codes)
            turn_state.last_reflector_ms = (
                float(sum(patch_outcome.iter_ms)) if patch_outcome.iter_ms else 0.0
            )
            turn_state.last_corrections = tuple(patch_outcome.corrections or ())

        combined_iters = prior_iter_ms + patch_outcome.iter_ms
        total_ms = prior_overhead_ms + (time.perf_counter_ns() - t0_ns) / 1_000_000.0
        total_aux_tokens = verdict.aux_tokens + patch_outcome.aux_tokens

        if (
            defer_patch_ticket is not None
            and patch_outcome.outcome == _c.OUTCOME_PATCHED
            and patch_outcome.patched_text
        ):
            base_codes = tuple(patch_outcome.reason_codes)
            ver_t1_ms = verdict.tier1_ms
            ver_t2_ms = verdict.verifier_ms
            ev_count = ledger_snap.evidence_item_count

            def _deferred_settle(
                delivered_ok: bool,
                delivery_codes: tuple[str, ...] | str,
            ) -> None:
                codes_tuple = (
                    (delivery_codes,)
                    if isinstance(delivery_codes, str)
                    else tuple(delivery_codes)
                )
                final_outcome = _c.OUTCOME_PATCHED if delivered_ok else _c.OUTCOME_REFLECTED_ONLY
                final_codes = _c.dedupe_codes(base_codes, codes_tuple)
                self._settle_turn(
                    turn_state,
                    outcome=final_outcome,
                    reason_codes=final_codes,
                    tier1_ms=ver_t1_ms,
                    verifier_ms=ver_t2_ms,
                    iter_ms=combined_iters,
                    total_ms=total_ms,
                    evidence_items=ev_count,
                    aux_tokens=total_aux_tokens,
                    aux_stage_timeouts=aux_timeouts,
                )

            if not defer_patch_ticket.attach_settlement(_deferred_settle):
                return None
            return patch_outcome.patched_text

        self._settle_turn(
            turn_state,
            outcome=patch_outcome.outcome,
            reason_codes=patch_outcome.reason_codes,
            tier1_ms=verdict.tier1_ms,
            verifier_ms=verdict.verifier_ms,
            iter_ms=combined_iters,
            total_ms=total_ms,
            evidence_items=ledger_snap.evidence_item_count,
            aux_tokens=total_aux_tokens,
            aux_stage_timeouts=aux_timeouts,
        )

        if patch_outcome.outcome == _c.OUTCOME_PATCHED and patch_outcome.patched_text:
            return patch_outcome.patched_text
        return None

    # ------------------------------------------------------------------
    # Background Async Audit & async_edit Follow-Up Pool (P1-3)
    # ------------------------------------------------------------------

    def _ensure_async_executor_unlocked(self) -> concurrent.futures.ThreadPoolExecutor:
        if self._async_executor is None:
            self._async_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=ASYNC_AUDIT_MAX_WORKERS,
                thread_name_prefix="hermes-reflexion-audit",
            )
        return self._async_executor

    def _register_ticket(self, ticket: AsyncFollowupTicket) -> None:
        evicted: AsyncFollowupTicket | None = None
        with self._async_lock:
            if self._closed:
                evicted = ticket
            else:
                if len(self._pending_tickets) >= ASYNC_AUDIT_MAX_PENDING:
                    evicted = next(iter(self._pending_tickets))
                    self._pending_tickets.pop(evicted, None)
                self._pending_tickets[ticket] = None
        if evicted is not None:
            evicted.finish(delivered_ok=False, code=_c.ASYNC_FOLLOWUP_SEND_FAILED)

    def _dispose_ticket(self, ticket: AsyncFollowupTicket) -> None:
        with self._async_lock:
            self._pending_tickets.pop(ticket, None)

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
        skip_tier0: bool = False,
    ) -> None:
        with turn_state.lock:
            turn_state.async_dispatched = True

        with self._async_lock:
            if self._closed or self._async_pending_count >= ASYNC_AUDIT_MAX_PENDING:
                saturated = True
                executor = None
            else:
                saturated = False
                self._async_pending_count += 1
                executor = self._ensure_async_executor_unlocked()

        if saturated or executor is None:
            with turn_state.lock:
                turn_state.async_dispatched = False
            self._settle_turn(
                turn_state,
                outcome=_c.OUTCOME_SKIPPED,
                reason_codes=(SKIP_ASYNC_QUEUE_SATURATED,),
                total_ms=prior_overhead_ms,
                evidence_items=scrubbed_ledger.evidence_item_count,
            )
            return

        telemetry_mgr = self._telemetry(turn_state.data_dir)
        ticket: AsyncFollowupTicket | None = None
        delivery_handle: Any = None
        registered_post_delivery = False
        has_delivery_channel = True

        if followup:
            bound_sk = capture_bound_session_key()
            delivery_handle = resolve_post_delivery(self.ctx)
            eff_sk = delivery_handle.session_key if delivery_handle is not None else bound_sk
            ticket = AsyncFollowupTicket(
                turn_state=turn_state,
                session_key=eff_sk,
                on_dispose=self._dispose_ticket,
            )
            self._register_ticket(ticket)
            if delivery_handle is not None:
                registered_post_delivery = register_post_delivery(
                    delivery_handle,
                    ticket,
                    ctx=self.ctx,
                    telemetry_mgr=telemetry_mgr,
                    is_closed_fn=self._is_closed,
                    is_newer_turn_fn=self._is_newer_turn_started,
                )
            host_isolated = is_host_isolated_context(self.ctx)
            has_delivery_channel = bool(
                registered_post_delivery
                or (host_isolated and supports_host_isolated_edit(self.ctx))
                or (
                    not host_isolated
                    and (
                        supports_host_isolated_edit(self.ctx)
                        or callable(getattr(self.ctx, "post_message", None))
                    )
                )
            )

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
                    is_background=True,
                    skip_tier0=skip_tier0,
                    has_delivery_channel=has_delivery_channel,
                    defer_patch_ticket=ticket,
                )
                if ticket is not None:
                    if not patched:
                        ticket.mark_already_settled()
                    elif registered_post_delivery and delivery_handle is not None:
                        complete_post_delivery_patch(
                            ctx=self.ctx,
                            handle=delivery_handle,
                            ticket=ticket,
                            patched_text=patched,
                            telemetry_mgr=telemetry_mgr,
                            is_closed_fn=self._is_closed,
                            is_newer_turn_fn=self._is_newer_turn_started,
                        )
                    else:
                        dispatch_direct_correction(
                            ctx=self.ctx,
                            ticket=ticket,
                            patched_text=patched,
                            telemetry_mgr=telemetry_mgr,
                            is_closed_fn=self._is_closed,
                            is_newer_turn_fn=self._is_newer_turn_started,
                        )
                return patched
            except Exception as exc:
                if ticket is not None:
                    ticket.mark_already_settled()
                telemetry_mgr.log_warning_once(
                    key=f"async_audit_err:{type(exc).__name__}",
                    event="async_audit_error",
                    code="ASYNC_AUDIT_FAILED",
                    error_type=type(exc).__name__,
                )
                total_ms = prior_overhead_ms + (time.perf_counter_ns() - t_job_ns) / 1_000_000.0
                self._settle_turn(
                    turn_state,
                    outcome=_c.OUTCOME_VERIFIER_ERROR,
                    reason_codes=(_c.ERR_LLM_PROVIDER_ERROR,),
                    total_ms=total_ms,
                    evidence_items=scrubbed_ledger.evidence_item_count,
                )
                return None

        copied_ctx = contextvars.copy_context()
        try:
            fut = executor.submit(copied_ctx.run, _audit_job)
        except Exception:
            if ticket is not None:
                ticket.mark_already_settled()
            with self._async_lock:
                self._async_pending_count = max(0, self._async_pending_count - 1)
            with turn_state.lock:
                turn_state.async_dispatched = False
            self._settle_turn(
                turn_state,
                outcome=_c.OUTCOME_SKIPPED,
                reason_codes=(SKIP_ASYNC_QUEUE_SATURATED,),
                total_ms=prior_overhead_ms,
                evidence_items=scrubbed_ledger.evidence_item_count,
            )
            return

        with self._async_lock:
            self._async_futures[fut] = turn_state

        def _on_done(done_fut: concurrent.futures.Future[Any]) -> None:
            with self._async_lock:
                self._async_futures.pop(done_fut, None)
                self._async_pending_count = max(0, self._async_pending_count - 1)
            if done_fut.cancelled():
                if ticket is not None:
                    ticket.mark_already_settled()
                self._settle_turn(
                    turn_state,
                    outcome=_c.OUTCOME_SKIPPED,
                    reason_codes=(_c.SKIP_ABORTED_OR_EMPTY,),
                    total_ms=prior_overhead_ms,
                    evidence_items=scrubbed_ledger.evidence_item_count,
                )

        fut.add_done_callback(_on_done)

    def _choose_correction(self, turn_state: _TurnState, patched: str) -> str:
        """Select standalone follow-up text (thin delegation shim for unit-test compatibility)."""
        return choose_correction(
            turn_state.cached_cfg.cfg,
            getattr(turn_state, "last_corrections", ()),
            patched,
        )

    def _correction_text(
        self,
        turn_state: _TurnState,
        corrected_text: str,
        *,
        elapsed_ms: int | None = None,
    ) -> str | None:
        """Gate and format the ``async_edit`` follow-up text (``None`` when suppressed)."""
        text, _suppress_code = format_correction_followup(
            turn_state,
            corrected_text,
            elapsed_ms=elapsed_ms,
        )
        return text

    def _maybe_post_correction(self, turn_state: _TurnState, corrected_text: str) -> None:
        """Direct-deliver ``async_edit`` correction via ``apply_correction_sync`` without worker sleep."""
        closed_fn = getattr(self, "_is_closed", None)
        if callable(closed_fn) and closed_fn():
            return
        newer_fn = getattr(self, "_is_newer_turn_started", None)
        telemetry_fn = getattr(self, "_telemetry", None)
        telemetry_mgr = (
            telemetry_fn(turn_state.data_dir)
            if callable(telemetry_fn) and getattr(turn_state, "data_dir", None) is not None
            else None
        )
        cfg = turn_state.cached_cfg.cfg
        delay_ms = max(0, int(getattr(cfg, "correction_followup_delay_ms", 0) or 0))
        register_fn = getattr(self, "_register_ticket", None)
        if delay_ms <= 0 or not callable(register_fn):
            apply_correction_sync(
                self.ctx,
                turn_state,
                corrected_text,
                telemetry_mgr=telemetry_mgr,
                is_closed_fn=closed_fn if callable(closed_fn) else None,
                is_newer_turn_fn=newer_fn if callable(newer_fn) else None,
            )
            return
        dispose_fn = getattr(self, "_dispose_ticket", None)
        ticket = AsyncFollowupTicket(
            turn_state=turn_state,
            session_key=capture_bound_session_key(),
            on_dispose=dispose_fn if callable(dispose_fn) else None,
        )
        register_fn(ticket)
        dispatch_direct_correction(
            ctx=self.ctx,
            ticket=ticket,
            patched_text=corrected_text,
            telemetry_mgr=telemetry_mgr,
            is_closed_fn=closed_fn if callable(closed_fn) else None,
            is_newer_turn_fn=newer_fn if callable(newer_fn) else None,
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

        user_text, constraints, inline_grounding = normalize_user_message_with_grounding(
            user_message
        )
        turn_key = self._make_turn_key(
            scope,
            turn_id=clean_turn,
            session_id=clean_sess,
            task_id=clean_task,
        )
        eff_mode = self._resolve_turn_stream_mode(cfg, clean_plat)
        self._record_latest_session_turn(scope, clean_sess, clean_turn)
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
            effective_stream_mode=eff_mode,
        )
        if cfg.verify_turn_grounding and inline_grounding:
            new_state.ledger.seed_turn_grounding(
                inline_grounding,
                authoritative=False,
                max_prior_turns=cfg.prior_tool_grounding_turns,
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
        """2. Tool observer hook: capture redacted evidence into ``_TurnState.ledger`` (0 RPCs)."""
        t0_ns = time.perf_counter_ns()
        data_dir = self._data_dir()
        scope = _scope_key(data_dir)
        turn_state = self._lookup_turn(
            scope,
            turn_id=turn_id,
            session_id=session_id,
            task_id=task_id,
        )
        if turn_state is None:
            if bool(self._safe_fork_origin()):
                return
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

    def on_post_api_request(
        self,
        *,
        session_id: str = "",
        task_id: str = "",
        turn_id: str = "",
        usage: dict[str, Any] | None = None,
        model: str = "",
    ) -> None:
        """3. API observer hook (0-lock, 0-RPC no-op keeping declared Manifest v2 hook surface intact)."""
        del session_id, task_id, turn_id, usage, model
        return None

    def on_pre_verify(
        self,
        *,
        session_id: str = "",
        turn_id: str = "",
        platform: str = "",
        model: str = "",
        coding: bool = False,
        attempt: int = 0,
        final_response: str = "",
        turn_grounding: Any = None,
    ) -> dict[str, str] | None:
        """4. In-turn stop gate: nudge Actor once on unresolved test/tool error (P1-D, P2-2)."""
        t0_ns = time.perf_counter_ns()
        clean_sess = (session_id or "").strip()
        clean_turn = (turn_id or "").strip()
        if (not clean_sess and not clean_turn) or attempt != 0:
            return None
        if not (bool(coding) or self.registered_hold_stream):
            return None

        data_dir = self._data_dir()
        scope = _scope_key(data_dir)
        turn_state = (
            self._lookup_turn(scope, turn_id=clean_turn, session_id=clean_sess)
            if clean_turn
            else self._lookup_turn_by_session(scope, clean_sess)
        )
        if turn_state is None or bool(self._safe_fork_origin()):
            return None

        cfg = turn_state.cached_cfg.cfg
        if self._safe_in_delegated_child() and not cfg.evaluate_subagents:
            return None
        if not cfg.enable_in_turn_pre_verify:
            return None

        with turn_state.lock:
            if platform and (not turn_state.platform or turn_state.platform == "cli"):
                turn_state.platform = str(platform).strip()
            if model and not turn_state.model:
                turn_state.model = str(model).strip()
            if cfg.verify_turn_grounding and turn_grounding is not None:
                turn_state.ledger.seed_turn_grounding(
                    turn_grounding,
                    authoritative=True,
                    max_prior_turns=cfg.prior_tool_grounding_turns,
                )
            eff_plat = turn_state.platform or "cli"
            saved_eff_mode = turn_state.effective_stream_mode
            ledger_snap = turn_state.ledger.snapshot()
            constraints = turn_state.constraints

        eff_mode = saved_eff_mode or self._resolve_turn_stream_mode(cfg, eff_plat)
        if eff_mode not in ("reconcile", "hold"):
            return None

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

    def _settle_ephemeral_skip(
        self,
        *,
        scope: str,
        data_dir: Path,
        cached_cfg: CachedProfileConfig,
        turn_id: str,
        session_id: str,
        platform: str,
        model: str,
        fallback_key: str,
        fork_origin: str,
        in_child: bool,
        raw_response: str,
        fenced_response: str,
        t0_ns: int,
    ) -> str | None:
        clean_turn = (turn_id or "").strip()
        eff_plat = (platform or "cli").strip() or "cli"
        ephemeral = _TurnState(
            scope_key=scope,
            data_dir=data_dir,
            turn_key=(scope, clean_turn or fallback_key),
            turn_id=clean_turn,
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
            outcome=_c.OUTCOME_SKIPPED,
            reason_codes=(_c.SKIP_INTERNAL_FORK,),
            total_ms=elapsed_ms,
            evidence_items=0,
        )
        split_cap = self._resolve_split_cap(cached_cfg, eff_plat)
        split_blocked = (
            split_cap is not None and max(len(raw_response), len(fenced_response)) > split_cap
        )
        return fail_open_return(self.ctx, raw_response, fenced_response, split_blocked=split_blocked)

    def on_transform_llm_output(
        self,
        *,
        response_text: str = "",
        session_id: str = "",
        model: str = "",
        platform: str = "",
        turn_id: str = "",
        turn_grounding: Any = None,
    ) -> str | None:
        """5. Primary pre-persistence verification & remediation seam (Plan §4, §5)."""
        t0_ns = time.perf_counter_ns()
        raw_response = response_text if isinstance(response_text, str) else str(response_text or "")
        fenced_response = strip_reflexion_echo_tags(raw_response)

        try:
            data_dir = self._data_dir()
            scope = _scope_key(data_dir)
            fork_origin = self._safe_fork_origin()
            in_child = self._safe_in_delegated_child()

            if bool(fork_origin):
                cached_cfg = self._cfg_cache.get(self.ctx, data_dir)
                self._check_stream_mode_drift(data_dir, cached_cfg.cfg)
                return self._settle_ephemeral_skip(
                    scope=scope,
                    data_dir=data_dir,
                    cached_cfg=cached_cfg,
                    turn_id=turn_id,
                    session_id=session_id,
                    platform=platform,
                    model=model,
                    fallback_key="fork",
                    fork_origin=fork_origin,
                    in_child=in_child,
                    raw_response=raw_response,
                    fenced_response=fenced_response,
                    t0_ns=t0_ns,
                )

            turn_state = self._lookup_turn(scope, turn_id=turn_id, session_id=session_id)
            if turn_state is None:
                cached_cfg = self._cfg_cache.get(self.ctx, data_dir)
                self._check_stream_mode_drift(data_dir, cached_cfg.cfg)
                if in_child and not cached_cfg.cfg.evaluate_subagents:
                    return self._settle_ephemeral_skip(
                        scope=scope,
                        data_dir=data_dir,
                        cached_cfg=cached_cfg,
                        turn_id=turn_id,
                        session_id=session_id,
                        platform=platform,
                        model=model,
                        fallback_key="subagent",
                        fork_origin="",
                        in_child=True,
                        raw_response=raw_response,
                        fenced_response=fenced_response,
                        t0_ns=t0_ns,
                    )

                eff_plat = (platform or "cli").strip() or "cli"
                clean_sess = (session_id or "").strip()
                clean_turn = (turn_id or "").strip()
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
                if cfg.verify_turn_grounding and turn_grounding is not None:
                    turn_state.ledger.seed_turn_grounding(
                        turn_grounding,
                        authoritative=True,
                        max_prior_turns=cfg.prior_tool_grounding_turns,
                    )
                eff_platform = turn_state.platform
                already_settled = turn_state.settled

            eff_mode = self._resolve_turn_stream_mode(cfg, eff_platform)
            with turn_state.lock:
                turn_state.effective_stream_mode = eff_mode

            split_cap = self._resolve_split_cap(cached_cfg, eff_platform)
            pre_split_blocked = (
                split_cap is not None and max(len(raw_response), len(fenced_response)) > split_cap
            )

            if already_settled:
                return fail_open_return(
                    self.ctx, raw_response, fenced_response, split_blocked=pre_split_blocked
                )

            if eff_mode in ("async_audit", "async_edit"):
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
                if (
                    eff_mode == "reconcile"
                    and not bool(getattr(constraints, "json_only", False))
                    and not self._is_cli_append_note_mode(cached_cfg, eff_platform)
                    and supports_persist_rewrite(self.ctx)
                ):
                    clean_patched = strip_correction_marker(patched_text).strip()
                    if clean_patched:
                        elapsed_ms = max(
                            0, round((time.perf_counter_ns() - t0_ns) / 1_000_000.0)
                        )
                        marker_str = format_correction_marker(cfg, elapsed_ms)
                        if split_cap is None or (
                            len(clean_patched) + 2 + len(marker_str) <= split_cap
                        ):
                            return f"{clean_patched}\n\n{marker_str}"
                return patched_text
            return fail_open_return(
                self.ctx, raw_response, fenced_response, split_blocked=pre_split_blocked
            )
        except Exception as exc:
            with contextlib.suppress(Exception):
                self._telemetry(self._data_dir()).log_warning_once(
                    key=f"transform_fail_open:{type(exc).__name__}",
                    event="transform_fail_open",
                    code="TRANSFORM_EXCEPTION_FAIL_OPEN",
                    error_type=type(exc).__name__,
                )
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
        turn_grounding: Any = None,
    ) -> None:
        """6. Post-turn hook: dispatch pre-redacted ``async_audit``/``async_edit`` jobs or settle fallback."""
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
            user_text, constraints, inline_grounding = normalize_user_message_with_grounding(
                user_message
            )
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
            if cached_cfg.cfg.verify_turn_grounding and inline_grounding:
                turn_state.ledger.seed_turn_grounding(
                    inline_grounding,
                    authoritative=False,
                    max_prior_turns=cached_cfg.cfg.prior_tool_grounding_turns,
                )

        with turn_state.lock:
            cfg_for_seed = turn_state.cached_cfg.cfg
            if platform and platform.strip():
                turn_state.platform = platform.strip()
            if model and not turn_state.model:
                turn_state.model = model.strip()
            if not turn_state.user_text and user_message:
                norm_text, norm_constraints, norm_inline = normalize_user_message_with_grounding(
                    user_message
                )
                turn_state.user_text = norm_text
                turn_state.constraints = norm_constraints
                if cfg_for_seed.verify_turn_grounding and norm_inline:
                    turn_state.ledger.seed_turn_grounding(
                        norm_inline,
                        authoritative=False,
                        max_prior_turns=cfg_for_seed.prior_tool_grounding_turns,
                    )
            if cfg_for_seed.verify_turn_grounding and turn_grounding is not None:
                turn_state.ledger.seed_turn_grounding(
                    turn_grounding,
                    authoritative=True,
                    max_prior_turns=cfg_for_seed.prior_tool_grounding_turns,
                )
            already_committed = turn_state.kpi_committed or turn_state.async_dispatched
            turn_aborted = turn_state.aborted
            saved_eff_mode = turn_state.effective_stream_mode
            saved_fenced = turn_state.fenced_response
            user_text = turn_state.user_text
            constraints = turn_state.constraints
            ledger_snap = turn_state.ledger.snapshot()
            prior_overhead_ms = turn_state.plugin_overhead_ms
            prior_iter_ms = tuple(turn_state.iter_ms)
            pre_verify_nudged = turn_state.pre_verify_nudged
            eff_platform = turn_state.platform or "cli"

        turn_state.clear_foreground()
        if already_committed:
            return

        if turn_aborted:
            self._settle_turn(
                turn_state,
                outcome=_c.OUTCOME_SKIPPED,
                reason_codes=(_c.SKIP_ABORTED_OR_EMPTY,),
                total_ms=prior_overhead_ms,
                evidence_items=ledger_snap.evidence_item_count,
            )
            return

        cfg = turn_state.cached_cfg.cfg
        eff_mode = saved_eff_mode or self._resolve_turn_stream_mode(cfg, eff_platform)
        with turn_state.lock:
            if not turn_state.effective_stream_mode:
                turn_state.effective_stream_mode = eff_mode
        raw_resp = (
            assistant_response
            if isinstance(assistant_response, str) and assistant_response
            else saved_fenced
        )
        fenced_resp = strip_reflexion_echo_tags(raw_resp or "")

        t0_decision = evaluate_tier0(
            fenced_response=fenced_resp,
            user_text=user_text,
            constraints=constraints,
            ledger=ledger_snap,
            cfg=cfg,
            fork_origin="",
            in_delegated_child=in_child,
            pre_verify_nudged=pre_verify_nudged,
            platform=eff_platform,
        )
        if not t0_decision.eligible:
            total_ms = prior_overhead_ms + (time.perf_counter_ns() - t0_ns) / 1_000_000.0
            self._settle_turn(
                turn_state,
                outcome=_c.OUTCOME_SKIPPED,
                reason_codes=(t0_decision.skip_code or _c.SKIP_ABORTED_OR_EMPTY,),
                total_ms=total_ms,
                evidence_items=ledger_snap.evidence_item_count,
            )
            return

        if eff_mode in ("async_audit", "async_edit"):
            scrubbed_user = bridge_redact(self.ctx, user_text, force=True)
            scrubbed_resp = bridge_redact(self.ctx, fenced_resp, force=True)
            for item in ledger_snap._items:
                if item.redacted_excerpt:
                    item.redacted_excerpt = bridge_redact(self.ctx, item.redacted_excerpt, force=True)
            for g_item in ledger_snap._grounding_items:
                if g_item.redacted_excerpt:
                    g_item.redacted_excerpt = bridge_redact(
                        self.ctx, g_item.redacted_excerpt, force=True
                    )
                if g_item.ref:
                    g_item.ref = (
                        _ev._sanitize_grounding_ref(
                            bridge_redact(self.ctx, g_item.ref, force=True)
                        )
                        or g_item.source
                    )
            hook_elapsed_ms = (time.perf_counter_ns() - t0_ns) / 1_000_000.0
            is_edit = eff_mode == "async_edit"
            self._submit_async_audit(
                turn_state=turn_state,
                scrubbed_user_text=scrubbed_user,
                constraints=constraints,
                scrubbed_ledger=ledger_snap,
                scrubbed_response=scrubbed_resp,
                prior_overhead_ms=prior_overhead_ms + hook_elapsed_ms,
                reflection_only=not is_edit,
                followup=is_edit,
                skip_tier0=True,
            )
            return

        self._run_verification_pipeline(
            turn_state=turn_state,
            fenced_response=fenced_resp,
            user_text=user_text,
            constraints=constraints,
            ledger_snap=ledger_snap,
            prior_iter_ms=prior_iter_ms,
            prior_overhead_ms=prior_overhead_ms,
            pre_verify_nudged=pre_verify_nudged,
            fork_origin="",
            in_delegated_child=in_child,
            force_reflection_only=True,
            split_cap=None,
            pre_split_blocked=False,
            t0_ns=t0_ns,
            ctx_for_redact=self.ctx,
            skip_tier0=True,
        )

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
        """7. Turn boundary cleanup: settle aborted/interrupted/vetoed turns once (P0-3, P1-D)."""
        del completed
        turn_aborted = bool(interrupted) or bool(failed)
        if bool(self._safe_fork_origin()):
            return

        data_dir = self._data_dir()
        scope = _scope_key(data_dir)
        clean_turn = (turn_id or "").strip()
        clean_sess = (session_id or "").strip()
        clean_task = (task_id or "").strip()

        turn_state = self._pop_turn(
            scope,
            turn_id=turn_id,
            session_id=session_id,
            task_id=task_id,
        )
        if turn_state is not None:
            if turn_aborted:
                with turn_state.lock:
                    turn_state.aborted = True
            if turn_state.needs_settlement():
                self._settle_aborted_turns([turn_state])

        if turn_aborted and (clean_turn or clean_sess or clean_task):
            def _matches_aborted(ts: _TurnState) -> bool:
                if ts.scope_key != scope:
                    return False
                if clean_turn:
                    return ts.turn_id == clean_turn
                if clean_sess:
                    return ts.session_id == clean_sess
                return bool(clean_task and ts.task_id == clean_task)

            with self._async_lock:
                inflight_states = [
                    ts for ts in self._async_futures.values() if _matches_aborted(ts)
                ]
                inflight_tickets = [
                    tk for tk in self._pending_tickets if _matches_aborted(tk.turn_state)
                ]

            for ts in inflight_states:
                with ts.lock:
                    ts.aborted = True
            for tk in inflight_tickets:
                with tk.lock:
                    tk.aborted = True
                tk.finish(delivered_ok=False, code=_c.ASYNC_FOLLOWUP_UNAVAILABLE)

    def on_session_finalize(
        self,
        *,
        session_id: str = "",
    ) -> None:
        """8. Session shutdown flush: drain async futures & timers and settle remaining tickets."""
        data_dir = self._data_dir()
        scope = _scope_key(data_dir)
        clean_sess = (session_id or "").strip()
        if clean_sess:
            leftover = self._pop_turn(scope, session_id=clean_sess)
            if leftover is not None and leftover.needs_settlement():
                self._settle_aborted_turns([leftover])

        cached_cfg = self._cfg_cache.get(self.ctx, data_dir)
        cfg = cached_cfg.cfg
        hook_cap_s = cached_cfg.hook_timeout_s
        max_async_s = float(_c.MAX_ASYNC_TOTAL_BUDGET_MS) / 1000.0
        if hook_cap_s > 0.0:
            drain_timeout_s = min(max_async_s, max(ASYNC_FINALIZE_MIN_WAIT_S, hook_cap_s * 0.5))
        else:
            drain_timeout_s = max_async_s

        deadline = time.monotonic() + max(MIN_DIRECT_WAIT_TIMEOUT_S, drain_timeout_s)

        def _matches_session(ts: _TurnState) -> bool:
            return not clean_sess or not ts.session_id or ts.session_id == clean_sess

        with self._async_lock:
            matched_futures = {
                fut: ts for fut, ts in self._async_futures.items() if _matches_session(ts)
            }

        if matched_futures:
            wait_s = max(MIN_DIRECT_WAIT_TIMEOUT_S, deadline - time.monotonic())
            concurrent.futures.wait(list(matched_futures), timeout=wait_s)

        with self._async_lock:
            pending_tickets = [
                tk for tk in self._pending_tickets if _matches_session(tk.turn_state)
            ]

        for ticket in pending_tickets:
            with ticket.lock:
                should_wait = not ticket.settled and (
                    ticket.awaiting_direct_timer or ticket.delivery_started
                )
            if should_wait:
                rem_s = max(0.0, deadline - time.monotonic())
                if rem_s > 0.0:
                    ticket.settled_event.wait(timeout=rem_s)
            if not ticket.settled_event.is_set():
                ticket.finish(delivered_ok=False, code=_c.ASYNC_FOLLOWUP_SEND_FAILED)

        for ts in matched_futures.values():
            with ts.lock:
                uncommitted = not ts.kpi_committed
                created_mono = ts.created_mono
            if uncommitted:
                self._settle_turn(
                    ts,
                    outcome=_c.OUTCOME_VERIFIER_TIMEOUT,
                    reason_codes=(_c.ERR_LLM_DEADLINE_TIMEOUT,),
                    total_ms=max(0.0, (time.monotonic() - created_mono) * 1000.0),
                )

        if clean_sess:
            with self._turns_lock:
                self._latest_session_turn.pop((scope, clean_sess), None)

        with contextlib.suppress(Exception):
            self._telemetry(data_dir).log_session_finalize_rollup(rolling_window=cfg.rolling_window)

    def close(self) -> None:
        """Unload callback registered via ``ctx.on_unload`` to release background workers & timers."""
        with self._async_lock:
            self._closed = True
            executor = self._async_executor
            self._async_executor = None
            pending_futures = dict(self._async_futures)
            self._async_futures.clear()
            pending_tickets = list(self._pending_tickets)
            self._pending_tickets.clear()
            self._async_pending_count = 0

        if executor is not None:
            with contextlib.suppress(Exception):
                executor.shutdown(wait=False, cancel_futures=True)

        running_futures = [fut for fut in pending_futures if not fut.done()]
        if running_futures:
            with contextlib.suppress(Exception):
                concurrent.futures.wait(running_futures, timeout=CLOSE_DRAIN_TIMEOUT_S)

        with self._async_lock:
            late_tickets = list(self._pending_tickets)
            self._pending_tickets.clear()

        for ticket in (*pending_tickets, *late_tickets):
            ticket.finish(delivered_ok=False, code=_c.ASYNC_FOLLOWUP_SEND_FAILED)

        with self._turns_lock:
            self._latest_session_turn.clear()

        for ts in pending_futures.values():
            with ts.lock:
                uncommitted = not ts.kpi_committed
                overhead_ms = ts.plugin_overhead_ms
            if uncommitted:
                self._settle_turn(
                    ts,
                    outcome=_c.OUTCOME_SKIPPED,
                    reason_codes=(_c.SKIP_ABORTED_OR_EMPTY,),
                    total_ms=overhead_ms,
                )

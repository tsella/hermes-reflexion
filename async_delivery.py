"""Guarded ``async_edit`` inline edit, ``state.db`` rewrite, dual-latch post-delivery, and fallback.

Isolates all optional private ``gateway.*`` imports (``gateway.session_context``,
``gateway.plugin_messages``, ``gateway.run``) behind ``importlib.import_module`` so ``runtime.py``
contains zero private Hermes core imports and degrades cleanly across patched, unpatched,
gateway-less, and ``plugins.isolation: host`` environments.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import contextvars
import importlib
import inspect
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Final

try:
    from . import constants as _c
    from .llm_parse import call_with_supported_kwargs
except ImportError:
    import constants as _c  # type: ignore[no-redef]
    from llm_parse import call_with_supported_kwargs  # type: ignore[no-redef]

__all__ = [
    "POST_DELIVERY_INFLIGHT_GRACE_S",
    "POST_DELIVERY_WAIT_S",
    "AsyncFollowupTicket",
    "PostDeliveryHandle",
    "apply_correction_async",
    "apply_correction_sync",
    "capture_bound_session_key",
    "choose_correction",
    "complete_post_delivery_patch",
    "dispatch_direct_correction",
    "format_correction_followup",
    "format_correction_marker",
    "format_edited_reply",
    "has_live_inprocess_gateway",
    "is_host_isolated_context",
    "post_correction_sync",
    "register_post_delivery",
    "resolve_post_delivery",
    "strip_correction_marker",
    "supports_host_isolated_edit",
    "supports_persist_rewrite",
]

POST_DELIVERY_WAIT_S: Final[float] = 25.0
POST_DELIVERY_INFLIGHT_GRACE_S: Final[float] = 5.0
_GATEWAY_REGISTER_TIMEOUT_S: Final[float] = 1.0
_PLATFORM_CLEAN_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9_.-]")
_SENTENCE_END_RE: Final[re.Pattern[str]] = re.compile(r"[.!?][\"')\]}]?(?=[ \t])")

_MARKER_BODY_PATTERN: Final[str] = (
    r"♻\ufe0f?[ \t]*(?:corrected(?:[ \t]+in[ \t]+\d+[ \t]*ms)?"
    r"|\*\(corrected(?:[ \t]+in[ \t]+\d+[ \t]*ms)?\)\*)"
)
_TRAILING_CORRECTION_MARKER_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?:\r?\n){{1,2}}[ \t]*{_MARKER_BODY_PATTERN}[ \t]*\Z"
)
_STANDALONE_CORRECTION_MARKER_RE: Final[re.Pattern[str]] = re.compile(
    rf"\A[ \t]*{_MARKER_BODY_PATTERN}[ \t]*\Z"
)

_KNOWN_EDIT_ERROR_CODES: Final[frozenset[str]] = frozenset({
    "turn_not_found",
    "edit_unsupported",
    "edit_refused",
    "partial_edit_failed",
    "no_conversation",
    "adapter_unavailable",
    "gateway_unavailable",
    "on_event_loop",
    "timeout",
})


def _safe_platform(platform: Any) -> str:
    cleaned = _PLATFORM_CLEAN_RE.sub("", str(platform or "").strip().lower())[:32]
    return cleaned or "unknown"


def is_host_isolated_context(ctx: Any) -> bool:
    """Return True when running inside the isolated ``plugin_host`` subprocess."""
    if os.environ.get("HERMES_PLUGIN_HOST_PROCESS", "").strip() == "1":
        return True
    return type(ctx).__name__ == "RemotePluginContext"


def _supports_ctx_method(ctx: Any, method_name: str) -> bool:
    if ctx is None:
        return False
    fn = getattr(ctx, method_name, None)
    if not callable(fn):
        return False
    if getattr(fn, "__name__", "") == "unsupported":
        return False
    methods = getattr(ctx, "_methods", None)
    if isinstance(methods, (set, frozenset, list, tuple)):
        return method_name in methods
    return True


def supports_persist_rewrite(ctx: Any) -> bool:
    """Return True when ``ctx.update_assistant_message`` is exposed and supported."""
    return _supports_ctx_method(ctx, "update_assistant_message")


def supports_host_isolated_edit(ctx: Any) -> bool:
    """Return True when ``ctx`` (including ``RemotePluginContext``) exposes RPC ``edit_reply``."""
    return _supports_ctx_method(ctx, "edit_reply")


def capture_bound_session_key() -> str:
    """Read the caller's task-local ``bound_session_key()`` on the hook thread when available."""
    try:
        _sc = importlib.import_module("gateway.session_context")
        bound_fn = getattr(_sc, "bound_session_key", None)
        if callable(bound_fn):
            return str(bound_fn() or "").strip()
        bound_env_fn = getattr(_sc, "bound_session_env", None)
        if callable(bound_env_fn):
            return str(bound_env_fn("HERMES_SESSION_KEY") or "").strip()
        env_fn = getattr(_sc, "get_session_env", None)
        if callable(env_fn):
            return str(env_fn("HERMES_SESSION_KEY", "") or "").strip()
    except Exception:
        pass
    return ""


def has_live_inprocess_gateway() -> bool:
    """Return True when a live ``GatewayRunner`` (or test-bound gateway seam) exists in-process."""
    try:
        _gwrun = importlib.import_module("gateway.run")
        runner_ref = getattr(_gwrun, "_gateway_runner_ref", None)
        runner = runner_ref() if callable(runner_ref) else None
        if runner is None:
            return False
        if bool(getattr(runner, "_running", False)):
            return True
        loop = getattr(runner, "_gateway_loop", None)
        if loop is not None:
            is_closed = getattr(loop, "is_closed", None)
            if not (callable(is_closed) and bool(is_closed())):
                return True
        with contextlib.suppress(Exception):
            _sc = importlib.import_module("gateway.session_context")
            bound_fn = getattr(_sc, "bound_session_key", None)
            if callable(bound_fn) and bool(bound_fn()):
                return True
        return False
    except Exception:
        return False


def strip_correction_marker(text: str) -> str:
    """Strip end-anchored ``♻️ corrected`` display markers without touching mid-response mentions."""
    if not isinstance(text, str) or not text:
        return ""
    if "♻" not in text:
        return text
    end = len(text)
    while end > 0:
        idx = text.rfind("♻", 0, end)
        if idx < 0:
            break
        p = idx
        while p > 0 and text[p - 1] in (" ", "\t"):
            p -= 1
        if p == 0:
            if _STANDALONE_CORRECTION_MARKER_RE.match(text, 0, end) is not None:
                return ""
            break
        nl_pos = p
        nl_count = 0
        while nl_count < 2 and nl_pos > 0 and text[nl_pos - 1] == "\n":
            nl_pos -= 1
            if nl_pos > 0 and text[nl_pos - 1] == "\r":
                nl_pos -= 1
            nl_count += 1
        if nl_count > 0 and _TRAILING_CORRECTION_MARKER_RE.match(text, nl_pos, end) is not None:
            end = nl_pos
            continue
        break
    if end == 0:
        return ""
    candidate = text[:end] if end < len(text) else text
    if _STANDALONE_CORRECTION_MARKER_RE.match(candidate) is not None:
        return ""
    return candidate


def format_correction_marker(cfg: Any, elapsed_ms: int) -> str:
    """Build ``♻️ corrected`` or ``♻️ corrected in <N>ms`` according to ``cfg``."""
    shown_ms = max(0, int(elapsed_ms))
    show_latency = bool(getattr(cfg, "correction_show_latency", _c.DEFAULT_CORRECTION_SHOW_LATENCY))
    return _c.CORRECTION_MARKER + (f" in {shown_ms}ms" if show_latency else "")


def _truncate_correction_note(body: str, max_chars: int = _c.CORRECTION_NOTE_MAX_CHARS) -> str:
    """Truncate ``body`` within ``max_chars`` on sentence/whitespace boundaries without mid-word cuts."""
    if len(body) <= max_chars:
        return body

    budget = max(1, max_chars - 1)
    window = body[:budget]
    if body[budget].isspace():
        trimmed = window.rstrip(" \t")
        return f"{trimmed}…"

    last_nl = window.rfind("\n")
    line_start = last_nl + 1
    tail_line = window[line_start:]

    sent_matches = list(_SENTENCE_END_RE.finditer(tail_line))
    if sent_matches and sent_matches[-1].end() >= max(12, len(tail_line) // 2):
        cut = window[: line_start + sent_matches[-1].end()].rstrip(" \t")
        return f"{cut}…"

    line_ws = max(tail_line.rfind(" "), tail_line.rfind("\t"))
    if line_ws > 0:
        cut = window[: line_start + line_ws].rstrip(" \t")
        return f"{cut}…"

    if last_nl > 0:
        prefix = window[:last_nl].rstrip(" \t")
        if len(prefix) + 2 <= max_chars:
            return f"{prefix}\n…"
        prev_ws = max(prefix.rfind(" "), prefix.rfind("\t"))
        if prev_ws > 0:
            trimmed_prev = prefix[:prev_ws].rstrip(" \t")
            return f"{trimmed_prev}…"
        return f"{prefix[: max(1, max_chars - 2)]}\n…"

    return f"{window}…"


def choose_correction(
    cfg: Any,
    corrections: Iterable[str] | None,
    patched_text: str,
) -> str:
    """Select standalone follow-up text according to ``cfg.correction_scope`` and length caps."""
    if getattr(cfg, "correction_scope", _c.DEFAULT_CORRECTION_SCOPE) == "full":
        return strip_correction_marker(patched_text)
    lines = [c.strip() for c in (corrections or ()) if isinstance(c, str) and c.strip()]
    if not lines:
        stripped = strip_correction_marker(patched_text or "").strip()
        if stripped and len(stripped) <= _c.CORRECTION_NOTE_MAX_CHARS:
            return stripped
        return ""
    return _truncate_correction_note("\n".join(lines), _c.CORRECTION_NOTE_MAX_CHARS)


def format_edited_reply(
    turn_state: Any,
    patched_text: str,
    *,
    elapsed_ms: int | None = None,
    age_ms: int | None = None,
) -> tuple[str | None, str | None]:
    """Gate and format the full in-place ``edit_reply`` body with trailing ``♻️ corrected`` marker."""
    try:
        cfg = turn_state.cached_cfg.cfg
        codes = set(getattr(turn_state, "last_reason_codes", ()) or ())
        if not (codes & _c.HARD_CONTRADICTION_CODES):
            return None, _c.ASYNC_FOLLOWUP_SOFT_ONLY
        plat = (getattr(turn_state, "platform", "") or "").strip().lower()
        if plat in _c.NON_DELIVERABLE_PLATFORMS:
            return None, _c.ASYNC_FOLLOWUP_NON_DELIVERABLE
        clean_patched = strip_correction_marker(patched_text).strip() if isinstance(patched_text, str) else ""
        if not clean_patched:
            return None, _c.ASYNC_FOLLOWUP_EMPTY
        eff_age_ms = (
            max(0, round((time.monotonic() - turn_state.created_mono) * 1000.0))
            if age_ms is None
            else max(0, int(age_ms))
        )
        if eff_age_ms > int(cfg.async_edit_max_age_ms):
            return None, _c.ASYNC_FOLLOWUP_STALE
        shown_ms = eff_age_ms if elapsed_ms is None else max(0, int(elapsed_ms))
        marker = format_correction_marker(cfg, shown_ms)
        return f"{clean_patched}\n\n{marker}", None
    except Exception:
        return None, _c.ASYNC_FOLLOWUP_EMPTY


def format_correction_followup(
    turn_state: Any,
    corrected_text: str,
    *,
    elapsed_ms: int | None = None,
    age_ms: int | None = None,
) -> tuple[str | None, str | None]:
    """Gate and format the ``async_edit`` follow-up message, or return a static suppression code."""
    try:
        cfg = turn_state.cached_cfg.cfg
        codes = set(getattr(turn_state, "last_reason_codes", ()) or ())
        if not (codes & _c.HARD_CONTRADICTION_CODES):
            return None, _c.ASYNC_FOLLOWUP_SOFT_ONLY
        plat = (getattr(turn_state, "platform", "") or "").strip().lower()
        if plat in _c.NON_DELIVERABLE_PLATFORMS:
            return None, _c.ASYNC_FOLLOWUP_NON_DELIVERABLE
        if not isinstance(corrected_text, str) or not corrected_text.strip():
            return None, _c.ASYNC_FOLLOWUP_EMPTY
        clean_body = strip_correction_marker(corrected_text).rstrip()
        if not clean_body.strip():
            return None, _c.ASYNC_FOLLOWUP_EMPTY
        eff_age_ms = (
            max(0, round((time.monotonic() - turn_state.created_mono) * 1000.0))
            if age_ms is None
            else max(0, int(age_ms))
        )
        if eff_age_ms > int(cfg.async_edit_max_age_ms):
            return None, _c.ASYNC_FOLLOWUP_STALE
        shown_ms = eff_age_ms if elapsed_ms is None else max(0, int(elapsed_ms))
        marker = format_correction_marker(cfg, shown_ms)
        body = f"{clean_body}\n\n{marker}"
        tmpl = str(cfg.correction_followup_template or "")
        if "{body}" not in tmpl:
            tmpl = _c.DEFAULT_CORRECTION_FOLLOWUP_TEMPLATE
        return tmpl.replace("{body}", body), None
    except Exception:
        return None, _c.ASYNC_FOLLOWUP_EMPTY


def _is_ok_delivery_result(res: Any) -> bool:
    return bool(res.get("ok") if isinstance(res, Mapping) else getattr(res, "ok", False))


def _emit_delivery_failure(
    telemetry_mgr: Any,
    *,
    key: str,
    via: str,
    exc: BaseException | None = None,
) -> None:
    warn_fn = getattr(telemetry_mgr, "log_warning_once", None) if telemetry_mgr is not None else None
    if callable(warn_fn):
        extra: dict[str, Any] = {"via": via}
        if exc is not None:
            extra["error_type"] = type(exc).__name__
        warn_fn(
            key=key,
            event="async_edit_followup_error",
            code=_c.ASYNC_FOLLOWUP_SEND_FAILED,
            **extra,
        )
    else:
        logging.getLogger(_c.LOGGER_NAME).debug(
            "event=async_edit_followup_error code=%s via=%s",
            _c.ASYNC_FOLLOWUP_SEND_FAILED,
            via,
        )


def _emit_persist_failure(telemetry_mgr: Any, exc: BaseException) -> None:
    warn_fn = getattr(telemetry_mgr, "log_warning_once", None) if telemetry_mgr is not None else None
    if callable(warn_fn):
        warn_fn(
            key=f"async_edit_persist_exc:{type(exc).__name__}",
            event="async_edit_persist_error",
            code="ASYNC_EDIT_PERSIST_FAILED",
            error_type=type(exc).__name__,
        )


@dataclass(frozen=True)
class PostDeliveryHandle:
    """Resolved gateway post-delivery target and turn generation captured on the hook thread."""

    target: Any
    session_key: str
    event_generation: int | None
    gateway_loop: Any
    plugin_id: str
    runner: Any = None


@dataclass(eq=False)
class AsyncFollowupTicket:
    """Coordinates dual-latch post-delivery, direct timers, and single KPI settlement."""

    turn_state: Any
    session_key: str = ""
    registered_post_delivery: bool = False
    delivery_handle: PostDeliveryHandle | None = None
    settle_fn: Callable[[bool, tuple[str, ...]], None] | None = None
    on_dispose: Callable[[AsyncFollowupTicket], None] | None = None
    patch_ready: concurrent.futures.Future[str | None] = field(
        default_factory=concurrent.futures.Future, repr=False
    )
    settled_event: threading.Event = field(default_factory=threading.Event, repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    reply_delivered: bool = False
    captured_loop: Any = field(default=None, repr=False)
    patched_text: str | None = None
    correction_claimed: bool = False
    aborted: bool = False
    delivery_started: bool = False
    delivery_abandoned: bool = False
    awaiting_direct_timer: bool = False
    settled: bool = False
    settled_code: str = ""
    settled_codes: tuple[str, ...] = ()
    timers: list[threading.Timer] = field(default_factory=list, repr=False)

    def add_timer(self, timer: threading.Timer) -> bool:
        with self.lock:
            if self.settled:
                return False
            self.timers.append(timer)
            return True

    def attach_settlement(self, settle_fn: Callable[[bool, tuple[str, ...]], None]) -> bool:
        """Bind deferred KPI settlement atomically; invoke immediately as failed if already closed."""
        with self.lock:
            already_settled = self.settled
            closed_codes = self.settled_codes or (
                (self.settled_code,) if self.settled_code else (_c.ASYNC_FOLLOWUP_SEND_FAILED,)
            )
            if not already_settled:
                self.settle_fn = settle_fn
        if already_settled:
            settle_fn(False, closed_codes)
            return False
        return True

    def mark_already_settled(self) -> None:
        with self.lock:
            self.settled = True
            self.settle_fn = None
            timers = list(self.timers)
            self.timers.clear()
        for timer in timers:
            timer.cancel()
        if not self.patch_ready.done():
            self.patch_ready.set_result(None)
        self.settled_event.set()
        if self.on_dispose is not None:
            self.on_dispose(self)

    def finish(
        self,
        *,
        delivered_ok: bool,
        code: str = "",
        codes: Iterable[str] = (),
    ) -> bool:
        resolved_codes = _c.dedupe_codes(tuple(codes), (code,) if code else ())
        if not resolved_codes:
            resolved_codes = (_c.ASYNC_FOLLOWUP_SEND_FAILED,)
        primary_code = code or resolved_codes[-1]

        with self.lock:
            if self.settled:
                return False
            self.settled = True
            self.settled_code = primary_code
            self.settled_codes = resolved_codes
            self.awaiting_direct_timer = False
            settle_cb = self.settle_fn
            self.settle_fn = None
            timers = list(self.timers)
            self.timers.clear()
        for timer in timers:
            timer.cancel()
        if self.on_dispose is not None:
            self.on_dispose(self)
        try:
            if settle_cb is not None:
                settle_cb(delivered_ok, resolved_codes)
        finally:
            self.settled_event.set()
        return True


def resolve_post_delivery(ctx: Any) -> PostDeliveryHandle | None:
    """Resolve ``PostDeliveryHandle`` on the hook thread where gateway ``ContextVar``s are bound."""
    if is_host_isolated_context(ctx):
        return None
    try:
        _sc = importlib.import_module("gateway.session_context")
        _gwpm = importlib.import_module("gateway.plugin_messages")
        _gwrun = importlib.import_module("gateway.run")

        session_key = _sc.bound_session_key()
        runner_ref = getattr(_gwrun, "_gateway_runner_ref", None)
        runner = runner_ref() if callable(runner_ref) else None
        if not session_key or runner is None:
            return None

        manager = getattr(ctx, "_manager", None)
        plugin_id = str(getattr(ctx, "plugin_id", "hermes-reflexion") or "hermes-reflexion")
        target, _refusal = _gwpm.resolve(
            runner,
            session_key=session_key,
            route=_gwpm.bound_route(),
            plugin_home=getattr(manager, "home_path", None),
            plugin_id=plugin_id,
        )
        adapter = getattr(target, "adapter", None)
        if target is None or adapter is None:
            return None
        if not callable(getattr(adapter, "register_post_delivery_callback", None)):
            return None

        turn_event_var = getattr(_sc, "_SESSION_TURN_EVENT", None)
        turn_event = (
            turn_event_var.get()
            if turn_event_var is not None and callable(getattr(turn_event_var, "get", None))
            else None
        )
        raw_gen = getattr(turn_event, "_hermes_run_generation", None) if turn_event is not None else None
        event_gen = int(raw_gen) if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) else None
        loop = getattr(runner, "_gateway_loop", None)
        return PostDeliveryHandle(
            target=target,
            session_key=str(session_key),
            event_generation=event_gen,
            gateway_loop=loop,
            plugin_id=plugin_id,
            runner=runner,
        )
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Unified Correction Pipeline (Step 0 Gate -> Step 1 Persist -> Step 2 Edit -> Step 3 Follow-Up)
# ---------------------------------------------------------------------------


def _is_aborted_or_closed(
    turn_state: Any,
    *,
    ticket: AsyncFollowupTicket | None,
    is_closed_fn: Callable[[], bool] | None,
) -> str | None:
    if is_closed_fn is not None and is_closed_fn():
        return _c.ASYNC_FOLLOWUP_SEND_FAILED
    if bool(getattr(turn_state, "aborted", False)) or (
        ticket is not None and bool(getattr(ticket, "aborted", False))
    ):
        return _c.ASYNC_FOLLOWUP_UNAVAILABLE
    return None


def _preflight_single_clock_gate(
    turn_state: Any,
    patched_text: str,
    *,
    ticket: AsyncFollowupTicket | None = None,
    is_closed_fn: Callable[[], bool] | None = None,
) -> tuple[str | None, int, str | None]:
    """Step 0: Single-clock gate checked once BEFORE any ``state.db`` or chat mutation (P2-1)."""
    abort_code = _is_aborted_or_closed(turn_state, ticket=ticket, is_closed_fn=is_closed_fn)
    if abort_code is not None:
        return None, 0, abort_code

    try:
        cfg = turn_state.cached_cfg.cfg
        codes = set(getattr(turn_state, "last_reason_codes", ()) or ())
        if not (codes & _c.HARD_CONTRADICTION_CODES):
            return None, 0, _c.ASYNC_FOLLOWUP_SOFT_ONLY
        plat = (getattr(turn_state, "platform", "") or "").strip().lower()
        if plat in _c.NON_DELIVERABLE_PLATFORMS:
            return None, 0, _c.ASYNC_FOLLOWUP_NON_DELIVERABLE
        clean_patched = strip_correction_marker(patched_text).strip() if isinstance(patched_text, str) else ""
        if not clean_patched:
            return None, 0, _c.ASYNC_FOLLOWUP_EMPTY
        frozen_elapsed_ms = max(0, round((time.monotonic() - turn_state.created_mono) * 1000.0))
        if frozen_elapsed_ms > int(cfg.async_edit_max_age_ms):
            return None, frozen_elapsed_ms, _c.ASYNC_FOLLOWUP_STALE
        return clean_patched, frozen_elapsed_ms, None
    except Exception:
        return None, 0, _c.ASYNC_FOLLOWUP_EMPTY


def _invoke_persist_sync(
    ctx: Any,
    turn_state: Any,
    clean_patched: str,
    *,
    session_key: str,
    telemetry_mgr: Any = None,
) -> dict[str, Any]:
    if not supports_persist_rewrite(ctx):
        return {}
    turn_id = str(getattr(turn_state, "turn_id", "") or "").strip()
    if not turn_id:
        return {}
    update_fn = getattr(ctx, "update_assistant_message", None)
    if not callable(update_fn):
        return {}
    opt_kw: dict[str, Any] = {}
    if session_key:
        opt_kw["session_key"] = session_key
    session_id = str(getattr(turn_state, "session_id", "") or "").strip()
    if session_id:
        opt_kw["session_id"] = session_id
    try:
        res, _ = call_with_supported_kwargs(
            update_fn,
            lambda **kw: update_fn(turn_id, clean_patched, **kw),
            optional_kwargs=opt_kw,
        )
        return dict(res) if isinstance(res, Mapping) else {}
    except Exception as exc:
        _emit_persist_failure(telemetry_mgr, exc)
        return {}


async def _invoke_persist_async(
    ctx: Any,
    turn_state: Any,
    clean_patched: str,
    *,
    session_key: str,
    telemetry_mgr: Any = None,
) -> dict[str, Any]:
    if not supports_persist_rewrite(ctx):
        return {}
    turn_id = str(getattr(turn_state, "turn_id", "") or "").strip()
    if not turn_id:
        return {}
    update_fn = getattr(ctx, "update_assistant_message", None)
    if not callable(update_fn):
        return {}
    if inspect.iscoroutinefunction(update_fn):
        opt_kw: dict[str, Any] = {}
        if session_key:
            opt_kw["session_key"] = session_key
        session_id = str(getattr(turn_state, "session_id", "") or "").strip()
        if session_id:
            opt_kw["session_id"] = session_id
        try:
            coro_or_res, _ = call_with_supported_kwargs(
                update_fn,
                lambda **kw: update_fn(turn_id, clean_patched, **kw),
                optional_kwargs=opt_kw,
            )
            res = await coro_or_res if asyncio.iscoroutine(coro_or_res) else coro_or_res
            return dict(res) if isinstance(res, Mapping) else {}
        except Exception as exc:
            _emit_persist_failure(telemetry_mgr, exc)
            return {}
    res = await asyncio.to_thread(
        _invoke_persist_sync,
        ctx,
        turn_state,
        clean_patched,
        session_key=session_key,
        telemetry_mgr=telemetry_mgr,
    )
    if asyncio.iscoroutine(res):
        try:
            awaited = await res
            return dict(awaited) if isinstance(awaited, Mapping) else {}
        except Exception as exc:
            _emit_persist_failure(telemetry_mgr, exc)
            return {}
    return res


def _invoke_ctx_edit_sync(
    ctx: Any,
    turn_id: str,
    edited_body: str,
    *,
    session_key: str,
    session_id: str = "",
) -> dict[str, Any] | None:
    if not turn_id or not supports_host_isolated_edit(ctx):
        return None
    edit_fn = getattr(ctx, "edit_reply", None)
    if not callable(edit_fn):
        return None
    opt_kw: dict[str, Any] = {}
    if session_key:
        opt_kw["session_key"] = session_key
    if session_id:
        opt_kw["session_id"] = session_id
    try:
        res, _ = call_with_supported_kwargs(
            edit_fn,
            lambda **kw: edit_fn(turn_id, edited_body, **kw),
            optional_kwargs=opt_kw,
        )
        return dict(res) if isinstance(res, Mapping) else {"ok": _is_ok_delivery_result(res)}
    except Exception:
        return {"ok": False, "edited": False, "all_edited": False, "partial": False, "error": "edit_refused"}


async def _invoke_gw_edit_reply(
    gw_edit_fn: Callable[..., Any],
    *,
    runner: Any,
    target: Any,
    turn_id: str,
    text: str,
    session_key: str,
    plugin_id: str,
) -> dict[str, Any]:
    """Invoke ``gateway.plugin_messages.edit_reply`` adapting positional/keyword seam parameters."""
    values_by_name: dict[str, Any] = {
        "runner": runner,
        "target": target,
        "turn_id": turn_id,
        "text": text,
        "session_key": session_key,
        "plugin_id": plugin_id,
        "wait_for_delivery": False,
    }
    try:
        sig = inspect.signature(gw_edit_fn)
        params = list(sig.parameters.values())
        has_varargs = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params)
        has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)
        named_known = all(
            p.name in values_by_name or p.default is not inspect.Parameter.empty
            for p in params
            if p.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        )
        if not has_varargs and named_known and params:
            pos_args: list[Any] = []
            kw_args: dict[str, Any] = {}
            for p in params:
                if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
                    continue
                if p.name not in values_by_name:
                    continue
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
                    pos_args.append(values_by_name[p.name])
                elif p.kind is inspect.Parameter.KEYWORD_ONLY:
                    kw_args[p.name] = values_by_name[p.name]
            if has_varkw:
                for k in ("session_key", "plugin_id"):
                    if k not in kw_args and not any(
                        p.name == k
                        and p.kind
                        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                        for p in params
                    ):
                        kw_args[k] = values_by_name[k]
            maybe_coro = gw_edit_fn(*pos_args, **kw_args)
        else:
            maybe_coro = gw_edit_fn(
                runner,
                target,
                turn_id,
                text,
                session_key=session_key,
                plugin_id=plugin_id,
            )
    except (ValueError, TypeError):
        maybe_coro = gw_edit_fn(
            runner,
            target,
            turn_id,
            text,
            session_key=session_key,
            plugin_id=plugin_id,
        )

    res = await maybe_coro if asyncio.iscoroutine(maybe_coro) else maybe_coro
    return dict(res) if isinstance(res, Mapping) else {"ok": _is_ok_delivery_result(res)}


def _inspect_edit_outcome(
    edit_res: Mapping[str, Any] | None,
    *,
    turn_state: Any,
    via: str,
    frozen_elapsed_ms: int,
    persisted_ok: bool,
    persist_codes: tuple[str, ...],
    registered_post_delivery: bool,
) -> tuple[tuple[bool, tuple[str, ...]] | None, bool]:
    """Evaluate Step 2 ``edit_res``. Returns ``(terminal_result_or_None, partial_edit)``."""
    if not isinstance(edit_res, Mapping):
        return None, False

    log = logging.getLogger(_c.LOGGER_NAME)
    plat_slug = _safe_platform(getattr(turn_state, "platform", ""))
    if bool(edit_res.get("all_edited")) is True:
        log.debug(
            "event=async_edit_in_place platform=%s via=%s shown_ms=%d persisted=%s",
            plat_slug,
            via,
            frozen_elapsed_ms,
            "true" if persisted_ok else "false",
        )
        return (True, (*persist_codes, _c.ASYNC_EDIT_IN_PLACE)), False

    raw_err = str(edit_res.get("error") or "").strip()
    safe_err = raw_err if raw_err in _KNOWN_EDIT_ERROR_CODES else "other"
    if registered_post_delivery and raw_err == "turn_not_found":
        log.debug(
            "event=async_edit_suppressed platform=%s via=%s reason=turn_not_found",
            plat_slug,
            via,
        )
        return (False, (*persist_codes, _c.ASYNC_FOLLOWUP_UNAVAILABLE)), False

    partial_edit = bool(edit_res.get("partial")) or raw_err == "partial_edit_failed"
    log.debug(
        "event=async_edit_fallback platform=%s via=%s reason=%s partial=%s",
        plat_slug,
        via,
        safe_err,
        "true" if partial_edit else "false",
    )
    return None, partial_edit


def apply_correction_sync(
    ctx: Any,
    turn_state: Any,
    patched_text: str,
    *,
    session_key: str = "",
    registered_post_delivery: bool = False,
    ticket: AsyncFollowupTicket | None = None,
    telemetry_mgr: Any = None,
    is_closed_fn: Callable[[], bool] | None = None,
    is_newer_turn_fn: Callable[[Any], bool] | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Execute unified synchronous Persist -> In-Place Edit -> Minimal Follow-Up correction pipeline."""
    log = logging.getLogger(_c.LOGGER_NAME)
    clean_patched, frozen_elapsed_ms, gate_fail = _preflight_single_clock_gate(
        turn_state,
        patched_text,
        ticket=ticket,
        is_closed_fn=is_closed_fn,
    )
    if clean_patched is None:
        return False, (gate_fail or _c.ASYNC_FOLLOWUP_EMPTY,)

    eff_sk = session_key or (ticket.session_key if ticket is not None else "")
    plat_slug = _safe_platform(getattr(turn_state, "platform", ""))
    cfg = turn_state.cached_cfg.cfg

    # Step 1: Persist clean marker-free patched_text to state.db when supported.
    persist_res = _invoke_persist_sync(
        ctx,
        turn_state,
        clean_patched,
        session_key=eff_sk,
        telemetry_mgr=telemetry_mgr,
    )
    if persist_res.get("already_corrected") is True:
        log.debug(
            "event=async_edit_idempotent_skip platform=%s code=%s",
            plat_slug,
            _c.ASYNC_EDIT_ALREADY_CORRECTED,
        )
        return False, (_c.ASYNC_EDIT_ALREADY_CORRECTED,)
    persisted_ok = bool(persist_res.get("updated"))
    persist_codes: tuple[str, ...] = (_c.ASYNC_EDIT_PERSISTED,) if persisted_ok else ()
    if persisted_ok:
        log.debug("event=async_edit_persist platform=%s code=%s", plat_slug, _c.ASYNC_EDIT_PERSISTED)

    abort_after_persist = _is_aborted_or_closed(turn_state, ticket=ticket, is_closed_fn=is_closed_fn)
    if abort_after_persist is not None:
        return False, (*persist_codes, abort_after_persist)

    # Step 2: Attempt in-place edit with FULL clean_patched + display marker.
    marker_str = format_correction_marker(cfg, frozen_elapsed_ms)
    edited_body = f"{clean_patched}\n\n{marker_str}"
    turn_id = str(getattr(turn_state, "turn_id", "") or "").strip()
    session_id = str(getattr(turn_state, "session_id", "") or "").strip()
    edit_res = _invoke_ctx_edit_sync(
        ctx,
        turn_id,
        edited_body,
        session_key=eff_sk,
        session_id=session_id,
    )
    terminal, partial_edit = _inspect_edit_outcome(
        edit_res,
        turn_state=turn_state,
        via="direct",
        frozen_elapsed_ms=frozen_elapsed_ms,
        persisted_ok=persisted_ok,
        persist_codes=persist_codes,
        registered_post_delivery=registered_post_delivery,
    )
    if terminal is not None:
        return terminal

    # Step 3: Fallback to decorated follow-up bubble (suppressed if Turn N+1 started or host-isolated).
    abort_before_followup = _is_aborted_or_closed(turn_state, ticket=ticket, is_closed_fn=is_closed_fn)
    if abort_before_followup is not None:
        return False, (*persist_codes, abort_before_followup)

    if is_newer_turn_fn is not None and bool(is_newer_turn_fn(turn_state)):
        log.debug(
            "event=async_edit_followup_suppressed platform=%s code=%s",
            plat_slug,
            _c.ASYNC_FOLLOWUP_STALE,
        )
        return False, (*persist_codes, _c.ASYNC_FOLLOWUP_STALE)

    if is_host_isolated_context(ctx):
        return False, (*persist_codes, _c.ASYNC_FOLLOWUP_UNAVAILABLE)

    eff_cfg = replace(cfg, correction_scope="minimal") if partial_edit else cfg
    note = choose_correction(
        eff_cfg,
        getattr(turn_state, "last_corrections", ()),
        clean_patched,
    )
    followup_text, suppress_code = format_correction_followup(
        turn_state,
        note,
        elapsed_ms=frozen_elapsed_ms,
        age_ms=frozen_elapsed_ms,
    )
    if not followup_text:
        return False, (*persist_codes, suppress_code or _c.ASYNC_FOLLOWUP_EMPTY)

    post_fn = getattr(ctx, "post_message", None)
    if not callable(post_fn):
        return False, (*persist_codes, _c.ASYNC_FOLLOWUP_UNAVAILABLE)

    try:
        res = post_fn(followup_text)
    except Exception as exc:
        _emit_delivery_failure(
            telemetry_mgr,
            key=f"async_followup_exc:direct:{type(exc).__name__}",
            via="direct",
            exc=exc,
        )
        return False, (*persist_codes, _c.ASYNC_FOLLOWUP_SEND_FAILED)

    if _is_ok_delivery_result(res):
        log.debug(
            "event=async_edit_followup platform=%s via=direct shown_ms=%d",
            plat_slug,
            frozen_elapsed_ms,
        )
        return True, (*persist_codes, _c.ASYNC_FOLLOWUP_DIRECT)

    _emit_delivery_failure(
        telemetry_mgr,
        key="async_followup_send_failed:direct",
        via="direct",
    )
    return False, (*persist_codes, _c.ASYNC_FOLLOWUP_SEND_FAILED)


async def apply_correction_async(
    *,
    ctx: Any,
    handle: PostDeliveryHandle,
    turn_state: Any,
    patched_text: str,
    ticket: AsyncFollowupTicket | None = None,
    telemetry_mgr: Any = None,
    is_closed_fn: Callable[[], bool] | None = None,
    is_newer_turn_fn: Callable[[Any], bool] | None = None,
) -> tuple[bool, tuple[str, ...]]:
    """Execute unified async gateway-loop Persist -> In-Place Edit -> Follow-Up correction pipeline."""
    log = logging.getLogger(_c.LOGGER_NAME)
    clean_patched, frozen_elapsed_ms, gate_fail = _preflight_single_clock_gate(
        turn_state,
        patched_text,
        ticket=ticket,
        is_closed_fn=is_closed_fn,
    )
    if clean_patched is None:
        return False, (gate_fail or _c.ASYNC_FOLLOWUP_EMPTY,)

    session_key = handle.session_key or (ticket.session_key if ticket is not None else "")
    plugin_id = handle.plugin_id
    plat_slug = _safe_platform(getattr(turn_state, "platform", ""))
    cfg = turn_state.cached_cfg.cfg

    # Step 1: Persist clean marker-free patched_text off the gateway event loop.
    persist_res = await _invoke_persist_async(
        ctx,
        turn_state,
        clean_patched,
        session_key=session_key,
        telemetry_mgr=telemetry_mgr,
    )
    if persist_res.get("already_corrected") is True:
        log.debug(
            "event=async_edit_idempotent_skip platform=%s code=%s",
            plat_slug,
            _c.ASYNC_EDIT_ALREADY_CORRECTED,
        )
        return False, (_c.ASYNC_EDIT_ALREADY_CORRECTED,)
    persisted_ok = bool(persist_res.get("updated"))
    persist_codes: tuple[str, ...] = (_c.ASYNC_EDIT_PERSISTED,) if persisted_ok else ()
    if persisted_ok:
        log.debug("event=async_edit_persist platform=%s code=%s", plat_slug, _c.ASYNC_EDIT_PERSISTED)

    abort_after_persist = _is_aborted_or_closed(turn_state, ticket=ticket, is_closed_fn=is_closed_fn)
    if abort_after_persist is not None:
        return False, (*persist_codes, abort_after_persist)

    # Step 2: Attempt in-place edit with FULL clean_patched + display marker.
    marker_str = format_correction_marker(cfg, frozen_elapsed_ms)
    edited_body = f"{clean_patched}\n\n{marker_str}"
    turn_id = str(getattr(turn_state, "turn_id", "") or "").strip()
    session_id = str(getattr(turn_state, "session_id", "") or "").strip()
    edit_res: dict[str, Any] | None = None

    if turn_id:
        gw_pm: Any = None
        with contextlib.suppress(Exception):
            gw_pm = importlib.import_module("gateway.plugin_messages")
        gw_edit_fn = getattr(gw_pm, "edit_reply", None) if gw_pm is not None else None

        runner = handle.runner
        if runner is None:
            with contextlib.suppress(Exception):
                _gwrun = importlib.import_module("gateway.run")
                runner_ref = getattr(_gwrun, "_gateway_runner_ref", None)
                runner = runner_ref() if callable(runner_ref) else None

        if callable(gw_edit_fn):
            try:
                edit_res = await _invoke_gw_edit_reply(
                    gw_edit_fn,
                    runner=runner,
                    target=handle.target,
                    turn_id=turn_id,
                    text=edited_body,
                    session_key=session_key,
                    plugin_id=plugin_id,
                )
            except asyncio.CancelledError:
                raise
            except TypeError:
                if supports_host_isolated_edit(ctx):
                    edit_res = await asyncio.to_thread(
                        _invoke_ctx_edit_sync,
                        ctx,
                        turn_id,
                        edited_body,
                        session_key=session_key,
                        session_id=session_id,
                    )
                else:
                    edit_res = {
                        "ok": False,
                        "edited": False,
                        "all_edited": False,
                        "partial": False,
                        "error": "edit_refused",
                    }
            except Exception:
                edit_res = {
                    "ok": False,
                    "edited": False,
                    "all_edited": False,
                    "partial": False,
                    "error": "edit_refused",
                }
        elif supports_host_isolated_edit(ctx):
            ctx_edit_fn = getattr(ctx, "edit_reply", None)
            if inspect.iscoroutinefunction(ctx_edit_fn):
                try:
                    opt_kw: dict[str, Any] = {}
                    if session_key:
                        opt_kw["session_key"] = session_key
                    if session_id:
                        opt_kw["session_id"] = session_id
                    coro, _ = call_with_supported_kwargs(
                        ctx_edit_fn,
                        lambda **kw: ctx_edit_fn(turn_id, edited_body, **kw),
                        optional_kwargs=opt_kw,
                    )
                    raw_edit = await coro
                    edit_res = (
                        dict(raw_edit)
                        if isinstance(raw_edit, Mapping)
                        else {"ok": _is_ok_delivery_result(raw_edit)}
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    edit_res = {
                        "ok": False,
                        "edited": False,
                        "all_edited": False,
                        "partial": False,
                        "error": "edit_refused",
                    }
            else:
                edit_res = await asyncio.to_thread(
                    _invoke_ctx_edit_sync,
                    ctx,
                    turn_id,
                    edited_body,
                    session_key=session_key,
                    session_id=session_id,
                )

    terminal, partial_edit = _inspect_edit_outcome(
        edit_res,
        turn_state=turn_state,
        via="post_delivery",
        frozen_elapsed_ms=frozen_elapsed_ms,
        persisted_ok=persisted_ok,
        persist_codes=persist_codes,
        registered_post_delivery=True,
    )
    if terminal is not None:
        return terminal

    # Step 3: Fallback to decorated follow-up bubble (suppressed if Turn N+1 started).
    abort_before_followup = _is_aborted_or_closed(turn_state, ticket=ticket, is_closed_fn=is_closed_fn)
    if abort_before_followup is not None:
        return False, (*persist_codes, abort_before_followup)

    if is_newer_turn_fn is not None and bool(is_newer_turn_fn(turn_state)):
        log.debug(
            "event=async_edit_followup_suppressed platform=%s code=%s",
            plat_slug,
            _c.ASYNC_FOLLOWUP_STALE,
        )
        return False, (*persist_codes, _c.ASYNC_FOLLOWUP_STALE)

    eff_cfg = replace(cfg, correction_scope="minimal") if partial_edit else cfg
    note = choose_correction(
        eff_cfg,
        getattr(turn_state, "last_corrections", ()),
        clean_patched,
    )
    followup_text, suppress_code = format_correction_followup(
        turn_state,
        note,
        elapsed_ms=frozen_elapsed_ms,
        age_ms=frozen_elapsed_ms,
    )
    if not followup_text:
        return False, (*persist_codes, suppress_code or _c.ASYNC_FOLLOWUP_EMPTY)

    abort_before_post = _is_aborted_or_closed(turn_state, ticket=ticket, is_closed_fn=is_closed_fn)
    if abort_before_post is not None:
        return False, (*persist_codes, abort_before_post)

    try:
        _gwpm = importlib.import_module("gateway.plugin_messages")
        result = await _gwpm.post(handle.target, followup_text, plugin_id=plugin_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _emit_delivery_failure(
            telemetry_mgr,
            key=f"async_followup_exc:post_delivery:{type(exc).__name__}",
            via="post_delivery",
            exc=exc,
        )
        return False, (*persist_codes, _c.ASYNC_FOLLOWUP_SEND_FAILED)

    if _is_ok_delivery_result(result):
        log.debug(
            "event=async_edit_followup platform=%s via=post_delivery shown_ms=%d",
            plat_slug,
            frozen_elapsed_ms,
        )
        return True, (*persist_codes, _c.ASYNC_FOLLOWUP_POST_DELIVERY)

    _emit_delivery_failure(
        telemetry_mgr,
        key="async_followup_send_failed:post_delivery",
        via="post_delivery",
    )
    return False, (*persist_codes, _c.ASYNC_FOLLOWUP_SEND_FAILED)


async def _finish_ticket_off_loop(
    ticket: AsyncFollowupTicket,
    *,
    delivered_ok: bool,
    codes: tuple[str, ...],
) -> None:
    try:
        await asyncio.to_thread(ticket.finish, delivered_ok=delivered_ok, codes=codes)
    except RuntimeError:
        ticket.finish(delivered_ok=delivered_ok, codes=codes)


async def _execute_ticket_correction_async(
    *,
    ctx: Any,
    handle: PostDeliveryHandle,
    ticket: AsyncFollowupTicket,
    patched_text: str,
    telemetry_mgr: Any = None,
    is_closed_fn: Callable[[], bool] | None = None,
    is_newer_turn_fn: Callable[[Any], bool] | None = None,
) -> None:
    if ticket.settled_event.is_set():
        return
    try:
        ok, codes = await apply_correction_async(
            ctx=ctx,
            handle=handle,
            turn_state=ticket.turn_state,
            patched_text=patched_text,
            ticket=ticket,
            telemetry_mgr=telemetry_mgr,
            is_closed_fn=is_closed_fn,
            is_newer_turn_fn=is_newer_turn_fn,
        )
    except asyncio.CancelledError:
        with ticket.lock:
            ticket.delivery_abandoned = True
        ticket.finish(delivered_ok=False, code=_c.ASYNC_FOLLOWUP_SEND_FAILED)
        raise
    except Exception as exc:
        _emit_delivery_failure(
            telemetry_mgr,
            key=f"async_followup_exc:post_delivery:{type(exc).__name__}",
            via="post_delivery",
            exc=exc,
        )
        await _finish_ticket_off_loop(
            ticket,
            delivered_ok=False,
            codes=(_c.ASYNC_FOLLOWUP_SEND_FAILED,),
        )
        return

    await _finish_ticket_off_loop(ticket, delivered_ok=ok, codes=codes)


def _arm_post_delivery_watchdog(ticket: AsyncFollowupTicket) -> None:
    def _on_post_delivery_watchdog() -> None:
        with ticket.lock:
            if ticket.settled:
                return
            in_flight = ticket.delivery_started and not ticket.delivery_abandoned
        if in_flight:
            grace_timer = threading.Timer(
                POST_DELIVERY_INFLIGHT_GRACE_S,
                lambda: ticket.finish(
                    delivered_ok=False,
                    code=_c.ASYNC_FOLLOWUP_SEND_FAILED,
                ),
            )
            grace_timer.daemon = True
            if ticket.add_timer(grace_timer):
                with contextlib.suppress(Exception):
                    grace_timer.start()
                return
        ticket.finish(
            delivered_ok=False,
            code=_c.ASYNC_FOLLOWUP_SEND_FAILED,
        )

    watchdog = threading.Timer(POST_DELIVERY_WAIT_S, _on_post_delivery_watchdog)
    watchdog.daemon = True
    if ticket.add_timer(watchdog):
        with contextlib.suppress(Exception):
            watchdog.start()


def register_post_delivery(
    handle: PostDeliveryHandle,
    ticket: AsyncFollowupTicket,
    *,
    ctx: Any = None,
    telemetry_mgr: Any = None,
    is_closed_fn: Callable[[], bool] | None = None,
    is_newer_turn_fn: Callable[[Any], bool] | None = None,
) -> bool:
    """Register a non-blocking (<0.1ms) dual-latch post-delivery callback (P0-2)."""
    target = handle.target
    adapter = getattr(target, "adapter", None)
    if adapter is None:
        return False
    session_key = handle.session_key

    async def _on_post_delivery() -> None:
        running_loop = asyncio.get_running_loop()
        run_now_patched: str | None = None
        with ticket.lock:
            if ticket.settled or ticket.aborted:
                return
            ticket.reply_delivered = True
            ticket.captured_loop = running_loop
            if ticket.patched_text and not ticket.correction_claimed:
                ticket.correction_claimed = True
                ticket.delivery_started = True
                run_now_patched = ticket.patched_text

        # Case B (99% of live turns, including all clean turns): return in <0.1ms so
        # BasePlatformAdapter releases _active_sessions[session_key] immediately!
        if run_now_patched is None:
            return

        # Case A: patch_ready already completed before main delivery finished.
        await _execute_ticket_correction_async(
            ctx=ctx,
            handle=handle,
            ticket=ticket,
            patched_text=run_now_patched,
            telemetry_mgr=telemetry_mgr,
            is_closed_fn=is_closed_fn,
            is_newer_turn_fn=is_newer_turn_fn,
        )

    def _try_register_on_adapter() -> bool:
        active_map = getattr(adapter, "_active_sessions", None)
        has_active_map = isinstance(active_map, Mapping)
        active = active_map.get(session_key) if has_active_map else None

        generation = handle.event_generation
        if generation is None and active is not None:
            raw_active_gen = getattr(active, "_hermes_run_generation", None)
            if isinstance(raw_active_gen, int) and not isinstance(raw_active_gen, bool):
                generation = int(raw_active_gen)

        callbacks_map = getattr(adapter, "_post_delivery_callbacks", None)
        has_callbacks_map = isinstance(callbacks_map, Mapping)
        existing = callbacks_map.get(session_key) if has_callbacks_map else None

        if isinstance(existing, tuple) and len(existing) == 2 and existing[0] is not None:
            existing_gen = int(existing[0])
            if generation is None:
                if active is None:
                    return False
                generation = existing_gen
            elif int(generation) != existing_gen:
                return False
        elif has_active_map and has_callbacks_map and active is None and existing is None:
            return False

        adapter.register_post_delivery_callback(session_key, _on_post_delivery, generation=generation)
        return not (has_callbacks_map and session_key not in callbacks_map)

    loop = handle.gateway_loop
    try:
        if isinstance(loop, asyncio.AbstractEventLoop) and loop.is_running():
            try:
                running_here = asyncio.get_running_loop()
            except RuntimeError:
                running_here = None
            if running_here is loop:
                registered = _try_register_on_adapter()
            else:
                async def _register_coro() -> bool:
                    return _try_register_on_adapter()

                fut = asyncio.run_coroutine_threadsafe(_register_coro(), loop)
                registered = bool(fut.result(timeout=_GATEWAY_REGISTER_TIMEOUT_S))
        else:
            registered = _try_register_on_adapter()
    except Exception:
        return False

    if registered:
        with ticket.lock:
            ticket.registered_post_delivery = True
            ticket.delivery_handle = handle
            if not ticket.session_key:
                ticket.session_key = session_key
    return registered


def complete_post_delivery_patch(
    *,
    ctx: Any,
    handle: PostDeliveryHandle,
    ticket: AsyncFollowupTicket,
    patched_text: str,
    telemetry_mgr: Any = None,
    is_closed_fn: Callable[[], bool] | None = None,
    is_newer_turn_fn: Callable[[Any], bool] | None = None,
) -> None:
    """Complete the worker-thread half of the dual-latch once ``patched_text`` is ready."""
    run_from_worker = False
    target_loop: Any = None
    already_terminated = False
    was_aborted = False

    with ticket.lock:
        if ticket.settled:
            return
        if ticket.aborted:
            already_terminated = True
            was_aborted = True
        elif ticket.delivery_abandoned:
            already_terminated = True
        else:
            ticket.patched_text = patched_text
            if not ticket.patch_ready.done():
                ticket.patch_ready.set_result(patched_text)
            if ticket.reply_delivered and not ticket.correction_claimed:
                ticket.correction_claimed = True
                ticket.delivery_started = True
                run_from_worker = True
                target_loop = ticket.captured_loop

    if already_terminated:
        ticket.finish(
            delivered_ok=False,
            code=_c.ASYNC_FOLLOWUP_UNAVAILABLE if was_aborted else _c.ASYNC_FOLLOWUP_SEND_FAILED,
        )
        return

    _arm_post_delivery_watchdog(ticket)
    if not run_from_worker:
        return

    active_loop: asyncio.AbstractEventLoop | None = None
    for cand_loop in (target_loop, handle.gateway_loop):
        if (
            isinstance(cand_loop, asyncio.AbstractEventLoop)
            and cand_loop.is_running()
            and not cand_loop.is_closed()
        ):
            active_loop = cand_loop
            break

    if active_loop is not None:
        coro = _execute_ticket_correction_async(
            ctx=ctx,
            handle=handle,
            ticket=ticket,
            patched_text=patched_text,
            telemetry_mgr=telemetry_mgr,
            is_closed_fn=is_closed_fn,
            is_newer_turn_fn=is_newer_turn_fn,
        )
        try:
            asyncio.run_coroutine_threadsafe(coro, active_loop)
            return
        except RuntimeError:
            coro.close()

    try:
        asyncio.run(
            _execute_ticket_correction_async(
                ctx=ctx,
                handle=handle,
                ticket=ticket,
                patched_text=patched_text,
                telemetry_mgr=telemetry_mgr,
                is_closed_fn=is_closed_fn,
                is_newer_turn_fn=is_newer_turn_fn,
            )
        )
    except BaseException:
        ticket.finish(delivered_ok=False, code=_c.ASYNC_FOLLOWUP_SEND_FAILED)


def post_correction_sync(
    ctx: Any,
    turn_state: Any,
    corrected_text: str,
    *,
    telemetry_mgr: Any = None,
    session_key: str = "",
    is_closed_fn: Callable[[], bool] | None = None,
    is_newer_turn_fn: Callable[[Any], bool] | None = None,
) -> tuple[bool, str]:
    """Backwards-compatible synchronous wrapper around ``apply_correction_sync``."""
    ok, codes = apply_correction_sync(
        ctx,
        turn_state,
        corrected_text,
        session_key=session_key,
        telemetry_mgr=telemetry_mgr,
        is_closed_fn=is_closed_fn,
        is_newer_turn_fn=is_newer_turn_fn,
    )
    return ok, (codes[-1] if codes else _c.ASYNC_FOLLOWUP_SEND_FAILED)


def dispatch_direct_correction(
    *,
    ctx: Any,
    ticket: AsyncFollowupTicket,
    patched_text: str,
    telemetry_mgr: Any = None,
    is_closed_fn: Callable[[], bool] | None = None,
    is_newer_turn_fn: Callable[[Any], bool] | None = None,
) -> None:
    """Deliver ``patched_text`` via ``apply_correction_sync``, offloading ``delay_ms > 0`` to ``Timer``."""
    if ticket.settled_event.is_set():
        return

    ts = ticket.turn_state
    clean_patched, _frozen_ms, gate_fail = _preflight_single_clock_gate(
        ts,
        patched_text,
        ticket=ticket,
        is_closed_fn=is_closed_fn,
    )
    if clean_patched is None:
        ticket.finish(delivered_ok=False, code=gate_fail or _c.ASYNC_FOLLOWUP_EMPTY)
        return

    host_isolated = is_host_isolated_context(ctx)
    can_edit = supports_host_isolated_edit(ctx)
    can_post = (not host_isolated) and callable(getattr(ctx, "post_message", None))
    if not can_edit and not can_post:
        ticket.finish(delivered_ok=False, code=_c.ASYNC_FOLLOWUP_UNAVAILABLE)
        return

    cfg = ts.cached_cfg.cfg
    delay_ms = max(0, int(getattr(cfg, "correction_followup_delay_ms", 0) or 0))
    if delay_ms <= 0:
        ok, codes = apply_correction_sync(
            ctx,
            ts,
            patched_text,
            session_key=ticket.session_key,
            registered_post_delivery=False,
            ticket=ticket,
            telemetry_mgr=telemetry_mgr,
            is_closed_fn=is_closed_fn,
            is_newer_turn_fn=is_newer_turn_fn,
        )
        ticket.finish(delivered_ok=ok, codes=codes)
        return

    def _delayed_apply() -> None:
        if ticket.settled_event.is_set():
            return
        ok, codes = apply_correction_sync(
            ctx,
            ts,
            patched_text,
            session_key=ticket.session_key,
            registered_post_delivery=False,
            ticket=ticket,
            telemetry_mgr=telemetry_mgr,
            is_closed_fn=is_closed_fn,
            is_newer_turn_fn=is_newer_turn_fn,
        )
        ticket.finish(delivered_ok=ok, codes=codes)

    copied_ctx = contextvars.copy_context()
    timer = threading.Timer(delay_ms / 1000.0, copied_ctx.run, args=(_delayed_apply,))
    timer.daemon = True
    with ticket.lock:
        if ticket.settled:
            return
        ticket.awaiting_direct_timer = True
        ticket.timers.append(timer)
    try:
        timer.start()
    except Exception:
        ticket.finish(delivered_ok=False, code=_c.ASYNC_FOLLOWUP_SEND_FAILED)

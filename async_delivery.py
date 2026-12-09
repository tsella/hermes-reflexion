"""Guarded ``async_edit`` correction formatting, post-delivery seam, and non-blocking direct fallback.

Isolates all optional private ``gateway.*`` imports (`gateway.session_context`,
`gateway.plugin_messages`, `gateway.run`) behind ``importlib.import_module`` so ``runtime.py``
contains zero private Hermes core imports and degrades cleanly to direct ``ctx.post_message``
or ``OUTCOME_REFLECTED_ONLY`` whenever unavailable or host-isolated.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import importlib
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final

try:
    from . import constants as _c
except ImportError:
    import constants as _c  # type: ignore[no-redef]

__all__ = [
    "POST_DELIVERY_INFLIGHT_GRACE_S",
    "POST_DELIVERY_WAIT_S",
    "AsyncFollowupTicket",
    "PostDeliveryHandle",
    "choose_correction",
    "dispatch_direct_correction",
    "format_correction_followup",
    "is_host_isolated_context",
    "post_correction_sync",
    "register_post_delivery",
    "resolve_post_delivery",
]

POST_DELIVERY_WAIT_S: Final[float] = 25.0
POST_DELIVERY_INFLIGHT_GRACE_S: Final[float] = 5.0
_GATEWAY_REGISTER_TIMEOUT_S: Final[float] = 1.0
_PLATFORM_CLEAN_RE: Final[re.Pattern[str]] = re.compile(r"[^a-z0-9_.-]")
_SENTENCE_END_RE: Final[re.Pattern[str]] = re.compile(r"[.!?][\"')\]}]?(?=[ \t])")


def _safe_platform(platform: Any) -> str:
    cleaned = _PLATFORM_CLEAN_RE.sub("", str(platform or "").strip().lower())[:32]
    return cleaned or "unknown"


def is_host_isolated_context(ctx: Any) -> bool:
    """Return True when running inside the isolated ``plugin_host`` subprocess."""
    if os.environ.get("HERMES_PLUGIN_HOST_PROCESS", "").strip() == "1":
        return True
    return type(ctx).__name__ == "RemotePluginContext"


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
        return patched_text
    lines = [c.strip() for c in (corrections or ()) if isinstance(c, str) and c.strip()]
    if not lines:
        stripped = (patched_text or "").strip()
        if stripped and len(stripped) <= _c.CORRECTION_NOTE_MAX_CHARS:
            return patched_text
        return ""
    return _truncate_correction_note("\n".join(lines), _c.CORRECTION_NOTE_MAX_CHARS)


def format_correction_followup(
    turn_state: Any,
    corrected_text: str,
    *,
    elapsed_ms: int | None = None,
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
        age_ms = max(0, int((time.monotonic() - turn_state.created_mono) * 1000))
        if age_ms > int(cfg.async_edit_max_age_ms):
            return None, _c.ASYNC_FOLLOWUP_STALE
        shown_ms = age_ms if elapsed_ms is None else max(0, int(elapsed_ms))
        marker = _c.CORRECTION_MARKER + (f" in {shown_ms}ms" if cfg.correction_show_latency else "")
        body = f"{corrected_text.rstrip()}\n\n{marker}"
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


@dataclass(frozen=True)
class PostDeliveryHandle:
    """Resolved gateway post-delivery target and turn generation captured on the hook thread."""

    target: Any
    session_key: str
    event_generation: int | None
    gateway_loop: Any
    plugin_id: str


@dataclass(eq=False)
class AsyncFollowupTicket:
    """Coordinates single KPI settlement across post-delivery, direct timers, and shutdown."""

    turn_state: Any
    settle_fn: Callable[[bool, str], None] | None = None
    on_dispose: Callable[[AsyncFollowupTicket], None] | None = None
    patch_ready: concurrent.futures.Future[str | None] = field(
        default_factory=concurrent.futures.Future, repr=False
    )
    settled_event: threading.Event = field(default_factory=threading.Event, repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    delivery_started: bool = False
    delivery_abandoned: bool = False
    awaiting_direct_timer: bool = False
    settled: bool = False
    settled_code: str = ""
    timers: list[threading.Timer] = field(default_factory=list, repr=False)

    def add_timer(self, timer: threading.Timer) -> bool:
        with self.lock:
            if self.settled:
                return False
            self.timers.append(timer)
            return True

    def attach_settlement(self, settle_fn: Callable[[bool, str], None]) -> bool:
        """Bind deferred KPI settlement atomically; invoke immediately as failed if already closed."""
        with self.lock:
            already_settled = self.settled
            closed_code = self.settled_code or _c.ASYNC_FOLLOWUP_SEND_FAILED
            if not already_settled:
                self.settle_fn = settle_fn
        if already_settled:
            settle_fn(False, closed_code)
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

    def finish(self, *, delivered_ok: bool, code: str) -> bool:
        with self.lock:
            if self.settled:
                return False
            self.settled = True
            self.settled_code = code
            self.awaiting_direct_timer = False
            settle_cb = self.settle_fn
            self.settle_fn = None
            timers = list(self.timers)
            self.timers.clear()
        for timer in timers:
            timer.cancel()
        try:
            if settle_cb is not None:
                settle_cb(delivered_ok, code)
        finally:
            self.settled_event.set()
            if self.on_dispose is not None:
                self.on_dispose(self)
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
        )
    except Exception:
        return None


def register_post_delivery(
    handle: PostDeliveryHandle,
    ticket: AsyncFollowupTicket,
    *,
    telemetry_mgr: Any = None,
    is_closed_fn: Callable[[], bool] | None = None,
) -> bool:
    """Safely register a post-delivery callback without clobbering Hermes core generation slots."""
    target = handle.target
    adapter = getattr(target, "adapter", None)
    if adapter is None:
        return False
    session_key = handle.session_key
    plugin_id = handle.plugin_id
    log = logging.getLogger(_c.LOGGER_NAME)

    async def _finish_off_loop(delivered_ok: bool, code: str) -> None:
        try:
            await asyncio.to_thread(ticket.finish, delivered_ok=delivered_ok, code=code)
        except RuntimeError:
            ticket.finish(delivered_ok=delivered_ok, code=code)

    async def _deliver() -> None:
        t_delivered = time.monotonic()
        with ticket.lock:
            ticket.delivery_started = True
        try:
            patched = await asyncio.wait_for(
                asyncio.wrap_future(ticket.patch_ready),
                timeout=POST_DELIVERY_WAIT_S,
            )
        except asyncio.CancelledError:
            with ticket.lock:
                ticket.delivery_abandoned = True
            ticket.finish(delivered_ok=False, code=_c.ASYNC_FOLLOWUP_SEND_FAILED)
            raise
        except Exception:
            with ticket.lock:
                ticket.delivery_abandoned = True
            await _finish_off_loop(False, _c.ASYNC_FOLLOWUP_SEND_FAILED)
            return

        if not patched or ticket.settled_event.is_set():
            return
        if is_closed_fn is not None and is_closed_fn():
            await _finish_off_loop(False, _c.ASYNC_FOLLOWUP_SEND_FAILED)
            return

        ts = ticket.turn_state
        reflector_ms = int(getattr(ts, "last_reflector_ms", 0) or 0)
        shown_ms = (
            reflector_ms
            if reflector_ms > 0
            else max(0, int((time.monotonic() - t_delivered) * 1000))
        )
        corrected = choose_correction(
            ts.cached_cfg.cfg,
            getattr(ts, "last_corrections", ()),
            patched,
        )
        text, suppress_code = format_correction_followup(ts, corrected, elapsed_ms=shown_ms)
        if not text:
            await _finish_off_loop(False, suppress_code or _c.ASYNC_FOLLOWUP_EMPTY)
            return

        if ticket.settled_event.is_set() or (is_closed_fn is not None and is_closed_fn()):
            await _finish_off_loop(False, _c.ASYNC_FOLLOWUP_SEND_FAILED)
            return

        try:
            _gwpm = importlib.import_module("gateway.plugin_messages")
            result = await _gwpm.post(target, text, plugin_id=plugin_id)
            if _is_ok_delivery_result(result):
                log.debug(
                    "event=async_edit_followup platform=%s via=post_delivery shown_ms=%d",
                    _safe_platform(getattr(ts, "platform", "")),
                    shown_ms,
                )
                await _finish_off_loop(True, _c.ASYNC_FOLLOWUP_POST_DELIVERY)
            else:
                _emit_delivery_failure(
                    telemetry_mgr,
                    key="async_followup_send_failed:post_delivery",
                    via="post_delivery",
                )
                await _finish_off_loop(False, _c.ASYNC_FOLLOWUP_SEND_FAILED)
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
            await _finish_off_loop(False, _c.ASYNC_FOLLOWUP_SEND_FAILED)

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

        adapter.register_post_delivery_callback(session_key, _deliver, generation=generation)
        return not (has_callbacks_map and session_key not in callbacks_map)

    loop = handle.gateway_loop
    try:
        if isinstance(loop, asyncio.AbstractEventLoop) and loop.is_running():
            try:
                running_here = asyncio.get_running_loop()
            except RuntimeError:
                running_here = None
            if running_here is loop:
                return _try_register_on_adapter()

            async def _register_coro() -> bool:
                return _try_register_on_adapter()

            fut = asyncio.run_coroutine_threadsafe(_register_coro(), loop)
            return bool(fut.result(timeout=_GATEWAY_REGISTER_TIMEOUT_S))
        return _try_register_on_adapter()
    except Exception:
        return False


def post_correction_sync(
    ctx: Any,
    turn_state: Any,
    corrected_text: str,
    *,
    telemetry_mgr: Any = None,
) -> tuple[bool, str]:
    """Execute one synchronous direct ``ctx.post_message`` send (no ``time.sleep``)."""
    cfg = turn_state.cached_cfg.cfg
    corrected = choose_correction(
        cfg,
        getattr(turn_state, "last_corrections", ()),
        corrected_text,
    )
    reflector_ms = int(getattr(turn_state, "last_reflector_ms", 0) or 0)
    text, suppress_code = format_correction_followup(
        turn_state,
        corrected,
        elapsed_ms=reflector_ms or None,
    )
    if not text:
        return False, suppress_code or _c.ASYNC_FOLLOWUP_EMPTY

    post_fn = getattr(ctx, "post_message", None)
    if not callable(post_fn):
        return False, _c.ASYNC_FOLLOWUP_UNAVAILABLE

    try:
        res = post_fn(text)
    except Exception as exc:
        _emit_delivery_failure(
            telemetry_mgr,
            key=f"async_followup_exc:direct:{type(exc).__name__}",
            via="direct",
            exc=exc,
        )
        return False, _c.ASYNC_FOLLOWUP_SEND_FAILED

    if _is_ok_delivery_result(res):
        logging.getLogger(_c.LOGGER_NAME).debug(
            "event=async_edit_followup platform=%s via=direct shown_ms=%d",
            _safe_platform(getattr(turn_state, "platform", "")),
            reflector_ms,
        )
        return True, _c.ASYNC_FOLLOWUP_DIRECT

    _emit_delivery_failure(
        telemetry_mgr,
        key="async_followup_send_failed:direct",
        via="direct",
    )
    return False, _c.ASYNC_FOLLOWUP_SEND_FAILED


def dispatch_direct_correction(
    *,
    ctx: Any,
    ticket: AsyncFollowupTicket,
    patched_text: str,
    telemetry_mgr: Any = None,
    is_closed_fn: Callable[[], bool] | None = None,
) -> None:
    """Deliver ``patched_text`` via ``ctx.post_message``, offloading ``delay_ms > 0`` to ``Timer``."""
    if ticket.settled_event.is_set() or (is_closed_fn is not None and is_closed_fn()):
        ticket.finish(delivered_ok=False, code=_c.ASYNC_FOLLOWUP_SEND_FAILED)
        return

    ts = ticket.turn_state
    cfg = ts.cached_cfg.cfg
    corrected = choose_correction(
        cfg,
        getattr(ts, "last_corrections", ()),
        patched_text,
    )
    reflector_ms = int(getattr(ts, "last_reflector_ms", 0) or 0)
    preview_text, suppress_code = format_correction_followup(
        ts,
        corrected,
        elapsed_ms=reflector_ms or None,
    )
    if not preview_text:
        ticket.finish(delivered_ok=False, code=suppress_code or _c.ASYNC_FOLLOWUP_EMPTY)
        return

    if not callable(getattr(ctx, "post_message", None)):
        ticket.finish(delivered_ok=False, code=_c.ASYNC_FOLLOWUP_UNAVAILABLE)
        return

    delay_ms = max(0, int(getattr(cfg, "correction_followup_delay_ms", 0) or 0))
    if delay_ms <= 0:
        ok, code = post_correction_sync(ctx, ts, patched_text, telemetry_mgr=telemetry_mgr)
        ticket.finish(delivered_ok=ok, code=code)
        return

    def _delayed_send() -> None:
        if ticket.settled_event.is_set() or (is_closed_fn is not None and is_closed_fn()):
            ticket.finish(delivered_ok=False, code=_c.ASYNC_FOLLOWUP_SEND_FAILED)
            return
        ok, code = post_correction_sync(ctx, ts, patched_text, telemetry_mgr=telemetry_mgr)
        ticket.finish(delivered_ok=ok, code=code)

    copied_ctx = contextvars.copy_context()
    timer = threading.Timer(delay_ms / 1000.0, copied_ctx.run, args=(_delayed_send,))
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

"""Unit and end-to-end runtime tests for hardened ``async_edit`` follow-up delivery and KPI accounting."""

from __future__ import annotations

import asyncio
import contextvars
import logging
import sys
import time
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from async_delivery import choose_correction, strip_correction_marker
from config import ReflexionConfig
from constants import (
    ASYNC_EDIT_ALREADY_CORRECTED,
    ASYNC_EDIT_HOST_ISOLATION_UNSUPPORTED,
    ASYNC_EDIT_IN_PLACE,
    ASYNC_EDIT_PERSISTED,
    ASYNC_FOLLOWUP_DIRECT,
    ASYNC_FOLLOWUP_NON_DELIVERABLE,
    ASYNC_FOLLOWUP_POST_DELIVERY,
    ASYNC_FOLLOWUP_SEND_FAILED,
    ASYNC_FOLLOWUP_SOFT_ONLY,
    ASYNC_FOLLOWUP_STALE,
    ASYNC_FOLLOWUP_UNAVAILABLE,
    CORRECTION_MARKER,
    CORRECTION_NOTE_MAX_CHARS,
    DEFAULT_CORRECTION_FOLLOWUP_TEMPLATE,
    DEFAULT_STREAM_MODE,
    EVIDENCE_CONTRADICTION,
    LOGGER_NAME,
    OUTCOME_PATCHED,
    OUTCOME_REFLECTED_ONLY,
    PURPOSE_REFLECT_ONLY,
    PURPOSE_REFLECT_PATCH,
    PURPOSE_TIER2_VERIFY,
    UNSUPPORTED_FABRICATION,
)
from runtime import ReflexionRuntime, _TurnState, effective_stream_mode
from storage import read_jsonl_tail
from telemetry import TelemetryManager, verify_kpi_partition


class _FakeCtx:
    def __init__(self) -> None:
        self.posted: list[str] = []

    def post_message(self, text: str) -> dict[str, Any]:
        self.posted.append(text)
        return {"ok": True, "message_id": "m1"}


def _make_turn_state(
    platform: str = "telegram",
    cfg: ReflexionConfig | None = None,
    created_mono: float | None = None,
) -> _TurnState:
    eff_cfg = cfg or ReflexionConfig(
        stream_mode="async_edit",
        correction_show_latency=True,
        correction_followup_delay_ms=0,
    )
    ts = _TurnState(
        scope_key="scope",
        data_dir=Path("/tmp"),
        turn_key=("scope", "t1"),
        turn_id="t1",
        session_id="s1",
        task_id="",
        platform=platform,
        model="",
        user_text="",
        constraints=None,  # type: ignore[arg-type]
        cached_cfg=types.SimpleNamespace(cfg=eff_cfg),  # type: ignore[arg-type]
    )
    if created_mono is not None:
        ts.created_mono = created_mono
    return ts


class _Self:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    def _correction_text(self, ts: _TurnState, text: str, **kwargs: Any) -> str | None:
        return ReflexionRuntime._correction_text(self, ts, text, **kwargs)  # type: ignore[arg-type]

    def _choose_correction(self, ts: _TurnState, patched: str) -> str:
        return ReflexionRuntime._choose_correction(self, ts, patched)  # type: ignore[arg-type]


def _run(ts: _TurnState, ctx: _FakeCtx, corrected: str = "the value is 42") -> list[str]:
    ReflexionRuntime._maybe_post_correction(_Self(ctx), ts, corrected)  # type: ignore[arg-type]
    return ctx.posted


# ---------------------------------------------------------------------------
# Existing Unit-Level Gate & Formatting Tests (Preserved)
# ---------------------------------------------------------------------------


def test_hard_contradiction_posts_decorated_followup() -> None:
    ctx = _FakeCtx()
    ts = _make_turn_state()
    ts.last_reason_codes = (EVIDENCE_CONTRADICTION,)
    posted = _run(ts, ctx)
    assert len(posted) == 1
    text = posted[0]
    assert "Correction to my previous message" in text
    assert "Slight" not in text
    assert "the value is 42" in text
    assert CORRECTION_MARKER in text
    assert "in " in text
    assert "ms" in text


def test_soft_fabrication_does_not_post() -> None:
    ctx = _FakeCtx()
    ts = _make_turn_state()
    ts.last_reason_codes = (UNSUPPORTED_FABRICATION,)
    assert _run(ts, ctx) == []


def test_no_codes_does_not_post() -> None:
    ctx = _FakeCtx()
    ts = _make_turn_state()
    ts.last_reason_codes = ()
    assert _run(ts, ctx) == []


def test_non_deliverable_platform_does_not_post() -> None:
    ctx = _FakeCtx()
    ts = _make_turn_state(platform="cron")
    ts.last_reason_codes = (EVIDENCE_CONTRADICTION,)
    assert _run(ts, ctx) == []


def test_stale_correction_skipped_by_max_age() -> None:
    ctx = _FakeCtx()
    cfg = ReflexionConfig(
        stream_mode="async_edit",
        async_edit_max_age_ms=1000,
        correction_followup_delay_ms=0,
    )
    ts = _make_turn_state(cfg=cfg, created_mono=time.monotonic() - 5.0)
    ts.last_reason_codes = (EVIDENCE_CONTRADICTION,)
    assert _run(ts, ctx) == []


def test_latency_hidden_when_flag_off() -> None:
    ctx = _FakeCtx()
    cfg = ReflexionConfig(
        stream_mode="async_edit",
        correction_show_latency=False,
        correction_followup_delay_ms=0,
    )
    ts = _make_turn_state(cfg=cfg)
    ts.last_reason_codes = (EVIDENCE_CONTRADICTION,)
    posted = _run(ts, ctx)
    assert len(posted) == 1
    assert "in " not in posted[0]
    assert "ms" not in posted[0]
    assert CORRECTION_MARKER in posted[0]


def test_custom_template_body_substitution() -> None:
    ctx = _FakeCtx()
    cfg = ReflexionConfig(
        stream_mode="async_edit",
        correction_show_latency=False,
        correction_followup_delay_ms=0,
        correction_followup_template="CORRECTION >>> {body}",
    )
    ts = _make_turn_state(cfg=cfg)
    ts.last_reason_codes = (EVIDENCE_CONTRADICTION,)
    posted = _run(ts, ctx)
    assert posted[0].startswith("CORRECTION >>> ")
    assert "the value is 42" in posted[0]


def test_missing_post_message_is_safe() -> None:
    ts = _make_turn_state()
    ts.last_reason_codes = (EVIDENCE_CONTRADICTION,)
    ReflexionRuntime._maybe_post_correction(_Self(object()), ts, "x")  # type: ignore[arg-type]


def test_async_edit_mode_accepted_and_defaults() -> None:
    c = ReflexionConfig(stream_mode="async_edit")
    assert c.stream_mode == "async_edit"
    assert c.correction_show_latency is True
    assert "{body}" in c.correction_followup_template


def test_elapsed_override_used_for_marker() -> None:
    ts = _make_turn_state()
    ts.last_reason_codes = (EVIDENCE_CONTRADICTION,)
    text = ReflexionRuntime._correction_text(object(), ts, "x", elapsed_ms=250)  # type: ignore[arg-type]
    assert text is not None
    assert "in 250ms" in text


def test_choose_correction_prefers_note() -> None:
    ts = _make_turn_state()
    ts.last_corrections = ("6 times 7 equals 42.",)
    out = ReflexionRuntime._choose_correction(
        _Self(_FakeCtx()),  # type: ignore[arg-type]
        ts,
        "a long fully rewritten answer here",
    )
    assert out == "6 times 7 equals 42."


def test_choose_correction_per_contradiction_lines() -> None:
    ts = _make_turn_state()
    ts.last_corrections = ("4 times 5 equals 20.", "6 times 7 equals 42.")
    out = ReflexionRuntime._choose_correction(_Self(_FakeCtx()), ts, "patched")  # type: ignore[arg-type]
    assert out == "4 times 5 equals 20.\n6 times 7 equals 42."


def test_choose_correction_caps_overlong_note() -> None:
    ts = _make_turn_state()
    ts.last_corrections = ("word " * 200,)
    out = ReflexionRuntime._choose_correction(_Self(_FakeCtx()), ts, "patched")  # type: ignore[arg-type]
    assert len(out) <= CORRECTION_NOTE_MAX_CHARS
    assert out.endswith("…")


# ---------------------------------------------------------------------------
# Wave-2 Truncation, Template Validation & Full Runtime End-to-End Tests
# ---------------------------------------------------------------------------


def test_template_missing_body_placeholder_falls_back_to_default() -> None:
    cfg = ReflexionConfig(
        stream_mode="async_edit",
        correction_followup_template="Static header with no placeholder",
    )
    assert cfg.correction_followup_template == DEFAULT_CORRECTION_FOLLOWUP_TEMPLATE


def test_choose_correction_suppresses_overlong_minimal_fallback_and_preserves_boundaries() -> None:
    minimal_cfg = ReflexionConfig(stream_mode="async_edit", correction_scope="minimal")
    full_cfg = ReflexionConfig(stream_mode="async_edit", correction_scope="full")

    long_rewrite = "Grounded full answer paragraph. " * 120  # > 3,500 chars
    assert choose_correction(minimal_cfg, (), long_rewrite) == ""
    assert choose_correction(full_cfg, (), long_rewrite) == long_rewrite

    # Short line 1 + long line 2 MUST preserve line 1 AND include line 2 content (never "line1…").
    line1 = "Port is 5432."
    line2 = "The configured request timeout is 30 seconds. " * 12
    multi_out = choose_correction(minimal_cfg, (line1, line2), "unused")
    assert len(multi_out) <= CORRECTION_NOTE_MAX_CHARS
    assert multi_out.startswith(f"{line1}\nThe configured request timeout is 30 seconds.")
    assert multi_out.endswith("…")

    # Near-limit line 1 + number "4200" at start of line 2 MUST NOT slice "4200" into "42…"
    # and MUST NOT append "…" directly onto intact line 1 ("...end.…").
    near_cap_line1 = ("alpha " * 65).strip() + "."  # 390 chars
    assert 388 <= len(near_cap_line1) <= 397
    num_out = choose_correction(minimal_cfg, (near_cap_line1, "42009988776655443322 active nodes."), "unused")
    assert len(num_out) <= CORRECTION_NOTE_MAX_CHARS
    assert num_out == f"{near_cap_line1}\n…"
    assert "4200" not in num_out
    assert "42…" not in num_out


class _MockRuntimeCtx:
    """Hermetic in-process runtime context supporting config, LLM, redaction, and post_message."""

    def __init__(
        self,
        data_dir: Path,
        settings: dict[str, Any],
        llm_fn: Callable[..., dict[str, Any]],
        *,
        post_handler: Callable[[str], Any] | None = None,
    ) -> None:
        self.plugin_id = "hermes-reflexion"
        self.state = types.SimpleNamespace(data_dir=str(data_dir))
        self._manager = types.SimpleNamespace(home_path=data_dir.parent)
        self._settings = dict(settings)
        self.posted: list[str] = []
        self._post_handler = post_handler
        self.seen_llm_calls: list[dict[str, Any]] = []

        def _complete_structured(**kwargs: Any) -> dict[str, Any]:
            self.seen_llm_calls.append(kwargs)
            return llm_fn(**kwargs)

        self.llm = types.SimpleNamespace(complete_structured=_complete_structured)

    def get_config(self, key: str, default: Any = None) -> Any:
        return self._settings.get(key, default)

    def redact_text(self, text: str, *, force: bool = False) -> str:
        del force
        return text

    def fork_origin(self) -> str:
        return ""

    def in_delegated_child(self) -> bool:
        return False

    def session_source(self) -> str:
        return "gateway"

    def post_message(self, text: str) -> Any:
        self.posted.append(text)
        if self._post_handler is not None:
            return self._post_handler(text)
        return types.SimpleNamespace(ok=True, message_id="direct-msg-1", error=None)


def _wait_for_patch_ready(rt: ReflexionRuntime, *, timeout: float = 3.0) -> None:
    """Block until the active pending ``AsyncFollowupTicket`` has published ``patch_ready``."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with rt._async_lock:
            tickets = list(rt._pending_tickets)
        if tickets and all(tk.patch_ready.done() for tk in tickets):
            return
        time.sleep(0.005)


def _drive_async_edit_turn(
    rt: ReflexionRuntime,
    *,
    turn_id: str = "t-1",
    session_id: str = "sess-1",
    platform: str = "telegram",
    draft: str = "Cluster check shows 99 healthy nodes.",
) -> None:
    pre_ret = rt.on_pre_llm_call(
        session_id=session_id,
        turn_id=turn_id,
        user_message="How many healthy nodes did kubectl report?",
        platform=platform,
    )
    assert pre_ret is None or ("context" in pre_ret and "<reflexion-memory>" in pre_ret["context"])
    rt.on_post_tool_call(
        tool_name="terminal",
        args={"command": "kubectl get nodes"},
        result='{"exit_code": 0, "output": "12 healthy nodes"}',
        session_id=session_id,
        turn_id=turn_id,
        status="ok",
    )
    # async_edit returns None immediately on transform_llm_output (0ms foreground blocking).
    assert (
        rt.on_transform_llm_output(
            response_text=draft,
            session_id=session_id,
            turn_id=turn_id,
            platform=platform,
        )
        is None
    )
    rt.on_post_llm_call(
        session_id=session_id,
        turn_id=turn_id,
        user_message="How many healthy nodes did kubectl report?",
        assistant_response=draft,
        platform=platform,
    )
    rt.on_session_end(session_id=session_id, turn_id=turn_id, completed=True)


def _hard_contradiction_llm(**kwargs: Any) -> dict[str, Any]:
    purpose = kwargs.get("purpose")
    if purpose == PURPOSE_TIER2_VERIFY:
        return {
            "parsed": {
                "flagged": True,
                "issues": [
                    {
                        "code": EVIDENCE_CONTRADICTION,
                        "confidence": 0.96,
                        "evidence_ref": "call#1:terminal",
                        "fix_directive": "Report 12 healthy nodes instead of 99.",
                    }
                ],
            },
            "text": "",
            "usage": {"total_tokens": 300},
        }
    if purpose == PURPOSE_REFLECT_PATCH:
        return {
            "parsed": {
                "reflection_lesson": "Verify reported cluster counts match terminal stdout.",
                "patched_response": "Cluster check shows 12 healthy nodes.",
                "corrections": ["Cluster check shows 12 healthy nodes (not 99)."],
            },
            "text": "",
            "usage": {"total_tokens": 450},
        }
    return {
        "parsed": {"reflection_lesson": "Verify reported cluster counts match terminal stdout."},
        "text": "",
        "usage": {"total_tokens": 180},
    }


class _RealisticAdapter:
    """Mirrors BasePlatformAdapter.register_post_delivery_callback / pop_post_delivery_callback."""

    def __init__(self) -> None:
        self._active_sessions: dict[str, Any] = {}
        self._post_delivery_callbacks: dict[str, Any] = {}
        self.raise_on_register: bool = False

    def register_post_delivery_callback(
        self,
        session_key: str,
        callback: Callable[[], Any],
        *,
        generation: int | None = None,
    ) -> None:
        if self.raise_on_register:
            raise RuntimeError("adapter post-delivery slot unavailable")
        existing = self._post_delivery_callbacks.get(session_key)
        if existing is not None:
            if isinstance(existing, tuple) and len(existing) == 2:
                existing_gen, existing_cb = existing
            else:
                existing_gen, existing_cb = None, existing
            if existing_gen is not None and generation is not None and int(generation) < int(existing_gen):
                return
            if callable(existing_cb) and (
                existing_gen is None or generation is None or int(existing_gen) == int(generation)
            ):
                prev_cb = existing_cb
                next_cb = callback

                async def _chained() -> None:
                    r1 = prev_cb()
                    if asyncio.iscoroutine(r1):
                        await r1
                    r2 = next_cb()
                    if asyncio.iscoroutine(r2):
                        await r2

                callback = _chained
        self._post_delivery_callbacks[session_key] = (
            callback if generation is None else (int(generation), callback)
        )

    def pop_post_delivery_callback(
        self,
        session_key: str,
        *,
        generation: int | None = None,
    ) -> Callable[[], Any] | None:
        entry = self._post_delivery_callbacks.get(session_key)
        if entry is None:
            return None
        if isinstance(entry, tuple) and len(entry) == 2:
            entry_gen, cb = entry
        else:
            entry_gen, cb = None, entry
        if generation is not None and (entry_gen is None or int(entry_gen) != int(generation)):
            return None
        self._post_delivery_callbacks.pop(session_key, None)
        return cb


def _install_fake_gateway_seams(
    monkeypatch: pytest.MonkeyPatch,
    *,
    adapter: _RealisticAdapter,
    session_key: str = "tg:chat-1",
    turn_event: Any = None,
    post_result: dict[str, Any] | None = None,
    delivery_order: list[str] | None = None,
) -> list[str]:
    sent_followups: list[str] = []
    turn_var: contextvars.ContextVar[Any] = contextvars.ContextVar("test_turn_ev", default=turn_event)
    turn_var.set(turn_event)

    fake_sc = types.ModuleType("gateway.session_context")
    fake_sc.bound_session_key = lambda: session_key  # type: ignore[attr-defined]
    fake_sc._SESSION_TURN_EVENT = turn_var  # type: ignore[attr-defined]
    fake_sc.get_session_env = lambda _k, default="": default  # type: ignore[attr-defined]

    target = types.SimpleNamespace(platform="telegram", chat_id="chat-1", adapter=adapter)

    async def _fake_post(_target: Any, text: str, *, plugin_id: str) -> dict[str, Any]:
        assert _target is target
        assert plugin_id == "hermes-reflexion"
        sent_followups.append(text)
        if delivery_order is not None:
            delivery_order.append("followup_correction")
        if post_result is not None:
            return dict(post_result)
        return {"ok": True, "message_id": "tg-msg-9001"}

    fake_gwpm = types.ModuleType("gateway.plugin_messages")
    fake_gwpm.bound_route = lambda: None  # type: ignore[attr-defined]
    fake_gwpm.resolve = lambda _runner, **_kw: (target, None)  # type: ignore[attr-defined]
    fake_gwpm.post = _fake_post  # type: ignore[attr-defined]

    runner = types.SimpleNamespace(_gateway_loop=None)
    fake_gwrun = types.ModuleType("gateway.run")
    fake_gwrun._gateway_runner_ref = lambda: runner  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "gateway.session_context", fake_sc)
    monkeypatch.setitem(sys.modules, "gateway.plugin_messages", fake_gwpm)
    monkeypatch.setitem(sys.modules, "gateway.run", fake_gwrun)
    return sent_followups


def test_post_delivery_ordering_and_busy_turn_generation_preservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify post-delivery chains behind (cur_gen, bg_release) without generation=None clobber."""
    data_dir = tmp_path / "data"
    adapter = _RealisticAdapter()
    session_key = "tg:busy-chat"
    cur_gen = 7
    order: list[str] = []

    # Simulate authority-run busy follow-up: _active_sessions holds stale generation 6 (or None),
    # while Hermes core registered (7, bg_release) and _SESSION_TURN_EVENT carries generation 7!
    adapter._active_sessions[session_key] = types.SimpleNamespace(_hermes_run_generation=6)

    async def _core_bg_release() -> None:
        order.append("core_bg_release")

    adapter.register_post_delivery_callback(session_key, _core_bg_release, generation=cur_gen)
    sent_followups = _install_fake_gateway_seams(
        monkeypatch,
        adapter=adapter,
        session_key=session_key,
        turn_event=types.SimpleNamespace(_hermes_run_generation=cur_gen),
        delivery_order=order,
    )

    ctx = _MockRuntimeCtx(
        data_dir,
        {"stream_mode": "async_edit", "correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _hard_contradiction_llm,
    )
    rt = ReflexionRuntime(ctx)
    try:
        _drive_async_edit_turn(rt, turn_id="t-post-deliv", platform="telegram")

        # Wait briefly for background worker to finish reflector before or during main reply delivery,
        # confirming KPI is NOT prematurely settled before post-delivery executes!
        _wait_for_patch_ready(rt)
        assert len(ctx.seen_llm_calls) == 2

        # Slot in adapter MUST still carry generation == cur_gen (never overwritten with generation=None!).
        raw_entry = adapter._post_delivery_callbacks.get(session_key)
        assert isinstance(raw_entry, tuple)
        assert raw_entry[0] == cur_gen
        assert ctx.posted == []

        # Simulate main reply finishing delivery, followed by Hermes core popping (session_key, cur_gen).
        order.append("main_reply_delivered")
        popped_cb = adapter.pop_post_delivery_callback(session_key, generation=cur_gen)
        assert popped_cb is not None
        asyncio.run(popped_cb())

        assert order == ["main_reply_delivered", "core_bg_release", "followup_correction"]
        assert len(sent_followups) == 1
        assert "Cluster check shows 12 healthy nodes (not 99)." in sent_followups[0]
        assert CORRECTION_MARKER in sent_followups[0]

        snap = TelemetryManager(data_dir).read_snapshot()
        assert verify_kpi_partition(snap["kpis"]) is True
        assert snap["kpis"]["patched"] == 1
        assert snap["kpis"]["reflected_only"] == 0
        ev = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
        assert ev["outcome"] == OUTCOME_PATCHED
        assert ASYNC_FOLLOWUP_POST_DELIVERY in ev["codes"]
    finally:
        rt.close()


def test_busy_turn_without_turn_event_preserves_core_slot_and_falls_back_to_direct(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When _SESSION_TURN_EVENT is unset and active is None, refuse clobbering (cur_gen, bg_release)."""
    data_dir = tmp_path / "data"
    adapter = _RealisticAdapter()
    session_key = "tg:no-event"
    cur_gen = 11
    core_released: list[bool] = []

    adapter._active_sessions.pop(session_key, None)
    adapter.register_post_delivery_callback(
        session_key,
        lambda: core_released.append(True),
        generation=cur_gen,
    )
    sent_post_delivery = _install_fake_gateway_seams(
        monkeypatch,
        adapter=adapter,
        session_key=session_key,
        turn_event=None,
    )

    ctx = _MockRuntimeCtx(
        data_dir,
        {"stream_mode": "async_edit", "correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _hard_contradiction_llm,
    )
    rt = ReflexionRuntime(ctx)
    try:
        _drive_async_edit_turn(rt, turn_id="t-no-clobber", platform="telegram")
        rt.on_session_finalize(session_id="sess-1")

        # Core's (cur_gen, bg_release) slot MUST remain intact and poppable by generation=cur_gen!
        popped = adapter.pop_post_delivery_callback(session_key, generation=cur_gen)
        assert popped is not None
        popped()
        assert core_released == [True]
        assert sent_post_delivery == []

        # Direct fallback delivered the correction and settled OUTCOME_PATCHED + ASYNC_FOLLOWUP_DIRECT.
        assert len(ctx.posted) == 1
        ev = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
        assert ev["outcome"] == OUTCOME_PATCHED
        assert ASYNC_FOLLOWUP_DIRECT in ev["codes"]
    finally:
        rt.close()


def test_post_delivery_registration_error_falls_back_to_nonblocking_direct_timer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Registration exceptions fall back to direct post, offloading delay_ms > 0 onto threading.Timer."""
    data_dir = tmp_path / "data"
    adapter = _RealisticAdapter()
    adapter.raise_on_register = True
    adapter._active_sessions["tg:err"] = types.SimpleNamespace(_hermes_run_generation=1)
    _install_fake_gateway_seams(
        monkeypatch,
        adapter=adapter,
        session_key="tg:err",
        turn_event=types.SimpleNamespace(_hermes_run_generation=1),
    )

    ctx = _MockRuntimeCtx(
        data_dir,
        {"stream_mode": "async_edit", "correction_followup_delay_ms": 80, "kpi_log_interval_turns": 0},
        _hard_contradiction_llm,
    )
    rt = ReflexionRuntime(ctx)
    try:
        _drive_async_edit_turn(rt, turn_id="t-reg-err", platform="telegram")
        # on_session_finalize drains both _async_futures and the 80ms direct-post Timer cleanly.
        rt.on_session_finalize(session_id="sess-1")

        assert len(ctx.posted) == 1
        ev = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
        assert ev["outcome"] == OUTCOME_PATCHED
        assert ASYNC_FOLLOWUP_DIRECT in ev["codes"]
    finally:
        rt.close()


def test_direct_send_failure_and_zero_pii_logging(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """PluginMessage(ok=False) settles OUTCOME_REFLECTED_ONLY and never logs raw error/message_id/PII."""
    data_dir = tmp_path / "data"
    sensitive_err = "HTTP 403 https://api.telegram.org/botSECRET_BOT_TOKEN_9988/sendMessage chat_id=777111"

    ctx_fail = _MockRuntimeCtx(
        data_dir,
        {"stream_mode": "async_edit", "correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _hard_contradiction_llm,
        post_handler=lambda _txt: types.SimpleNamespace(
            ok=False,
            message_id="raw-msg-secret-42",
            error=sensitive_err,
        ),
    )
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    rt_fail = ReflexionRuntime(ctx_fail)
    try:
        _drive_async_edit_turn(rt_fail, turn_id="t-send-fail", platform="telegram")
        rt_fail.on_session_finalize(session_id="sess-1")
    finally:
        rt_fail.close()

    ev_fail = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
    assert ev_fail["outcome"] == OUTCOME_REFLECTED_ONLY
    assert ASYNC_FOLLOWUP_SEND_FAILED in ev_fail["codes"]
    snap = TelemetryManager(data_dir).read_snapshot()
    assert verify_kpi_partition(snap["kpis"]) is True
    assert snap["kpis"]["patched"] == 0
    assert snap["kpis"]["reflected_only"] == 1
    assert (data_dir / "episodic_memory.json").is_file()

    # Also run a successful direct post at DEBUG level to verify zero INFO noise & zero message_id!
    ctx_ok = _MockRuntimeCtx(
        data_dir,
        {"stream_mode": "async_edit", "correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _hard_contradiction_llm,
        post_handler=lambda _txt: {"ok": True, "message_id": "raw-msg-secret-99"},
    )
    rt_ok = ReflexionRuntime(ctx_ok)
    try:
        _drive_async_edit_turn(rt_ok, turn_id="t-send-ok", platform="telegram")
        rt_ok.on_session_finalize(session_id="sess-1")
    finally:
        rt_ok.close()

    for rec in caplog.records:
        msg = rec.getMessage()
        assert "SECRET_BOT_TOKEN_9988" not in msg
        assert "api.telegram.org" not in msg
        assert "777111" not in msg
        assert "raw-msg-secret" not in msg
        assert "message_id=" not in msg
        assert not msg.startswith("hermes_reflexion:")
        if "event=async_edit_followup " in msg:
            assert rec.levelno == logging.DEBUG


def test_soft_fabrication_and_non_deliverable_use_reflect_only_and_settle_truthfully(
    tmp_path: Path,
) -> None:
    """Soft issues and non-deliverable platforms skip reflect_patch tokens and settle reflected_only."""
    data_dir = tmp_path / "data"

    def _soft_llm(**kwargs: Any) -> dict[str, Any]:
        if kwargs.get("purpose") == PURPOSE_TIER2_VERIFY:
            return {
                "parsed": {
                    "flagged": True,
                    "issues": [
                        {
                            "code": UNSUPPORTED_FABRICATION,
                            "confidence": 0.91,
                            "evidence_ref": "call#1:terminal",
                            "fix_directive": "Drop unverified latency claim.",
                        }
                    ],
                },
                "text": "",
                "usage": {"total_tokens": 220},
            }
        return {
            "parsed": {"reflection_lesson": "Do not extrapolate latency numbers beyond stdout."},
            "text": "",
            "usage": {"total_tokens": 140},
        }

    ctx_soft = _MockRuntimeCtx(
        data_dir,
        {"stream_mode": "async_edit", "correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _soft_llm,
    )
    rt_soft = ReflexionRuntime(ctx_soft)
    try:
        _drive_async_edit_turn(rt_soft, turn_id="t-soft", platform="telegram")
        rt_soft.on_session_finalize(session_id="sess-1")
    finally:
        rt_soft.close()

    assert [c["purpose"] for c in ctx_soft.seen_llm_calls] == [
        PURPOSE_TIER2_VERIFY,
        PURPOSE_REFLECT_ONLY,
    ]
    assert ctx_soft.posted == []
    ev_soft = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
    assert ev_soft["outcome"] == OUTCOME_REFLECTED_ONLY
    assert ASYNC_FOLLOWUP_SOFT_ONLY in ev_soft["codes"]

    # Non-deliverable platform ("cron") with hard contradiction ALSO forces PURPOSE_REFLECT_ONLY!
    ctx_cron = _MockRuntimeCtx(
        data_dir,
        {"stream_mode": "async_edit", "correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _hard_contradiction_llm,
    )
    rt_cron = ReflexionRuntime(ctx_cron)
    try:
        _drive_async_edit_turn(rt_cron, turn_id="t-cron", platform="cron")
        rt_cron.on_session_finalize(session_id="sess-1")
    finally:
        rt_cron.close()

    assert [c["purpose"] for c in ctx_cron.seen_llm_calls] == [
        PURPOSE_TIER2_VERIFY,
        PURPOSE_REFLECT_ONLY,
    ]
    assert ctx_cron.posted == []
    ev_cron = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
    assert ev_cron["outcome"] == OUTCOME_REFLECTED_ONLY
    assert ASYNC_FOLLOWUP_NON_DELIVERABLE in ev_cron["codes"]


def test_stale_turn_settles_reflected_only_without_posting(tmp_path: Path) -> None:
    """When verification+reflection exceeds async_edit_max_age_ms, turn settles reflected_only."""
    data_dir = tmp_path / "data"

    def _slow_reflector_llm(**kwargs: Any) -> dict[str, Any]:
        if kwargs.get("purpose") == PURPOSE_REFLECT_PATCH:
            # Sleep untouched; instead we expire turn_state via async_edit_max_age_ms=1000 & 1.1s sleep.
            time.sleep(1.08)
        return _hard_contradiction_llm(**kwargs)

    ctx = _MockRuntimeCtx(
        data_dir,
        {
            "stream_mode": "async_edit",
            "async_edit_max_age_ms": 1000,
            "correction_followup_delay_ms": 0,
            "kpi_log_interval_turns": 0,
        },
        _slow_reflector_llm,
    )
    rt = ReflexionRuntime(ctx)
    try:
        _drive_async_edit_turn(rt, turn_id="t-stale", platform="telegram")
        rt.on_session_finalize(session_id="sess-1")
    finally:
        rt.close()

    assert ctx.posted == []
    ev = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
    assert ev["outcome"] == OUTCOME_REFLECTED_ONLY
    assert ASYNC_FOLLOWUP_STALE in ev["codes"]


def test_uninvoked_post_delivery_callback_settles_once_on_finalize_and_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the adapter never invokes _deliver, on_session_finalize / close() guarantees single settlement."""
    data_dir = tmp_path / "data"
    adapter = _RealisticAdapter()
    session_key = "tg:abandoned"
    adapter._active_sessions[session_key] = types.SimpleNamespace(_hermes_run_generation=3)
    sent_followups = _install_fake_gateway_seams(
        monkeypatch,
        adapter=adapter,
        session_key=session_key,
        turn_event=types.SimpleNamespace(_hermes_run_generation=3),
    )

    ctx = _MockRuntimeCtx(
        data_dir,
        {"stream_mode": "async_edit", "correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _hard_contradiction_llm,
    )
    rt = ReflexionRuntime(ctx)
    t0 = time.monotonic()
    _drive_async_edit_turn(rt, turn_id="t-uninvoked-fin", platform="telegram")
    rt.on_session_finalize(session_id="sess-1")
    elapsed_s = time.monotonic() - t0
    assert elapsed_s < 2.0

    # Late invocation of the orphan callback after finalize MUST NOT post or double-settle!
    late_cb = adapter.pop_post_delivery_callback(session_key, generation=3)
    assert late_cb is not None
    asyncio.run(late_cb())
    assert sent_followups == []

    # Second turn settled via close() without on_session_finalize
    adapter._active_sessions[session_key] = types.SimpleNamespace(_hermes_run_generation=4)
    _install_fake_gateway_seams(
        monkeypatch,
        adapter=adapter,
        session_key=session_key,
        turn_event=types.SimpleNamespace(_hermes_run_generation=4),
    )
    _drive_async_edit_turn(rt, turn_id="t-uninvoked-close", platform="telegram")
    deadline = time.monotonic() + 3.0
    while len(ctx.seen_llm_calls) < 4 and time.monotonic() < deadline:
        time.sleep(0.01)
    rt.close()

    events = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=10)
    assert len(events) == 2
    assert all(ev["outcome"] == OUTCOME_REFLECTED_ONLY for ev in events)
    assert all(ASYNC_FOLLOWUP_SEND_FAILED in ev["codes"] for ev in events)
    snap = TelemetryManager(data_dir).read_snapshot()
    assert verify_kpi_partition(snap["kpis"]) is True
    assert snap["kpis"]["turns_seen"] == 2
    assert snap["kpis"]["reflected_only"] == 2


def test_host_isolation_remote_plugin_context_degrades_cleanly(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Under RemotePluginContext (host isolation), async_edit degrades to reflect_only + warn once."""
    data_dir = tmp_path / "data"
    base_ctx = _MockRuntimeCtx(
        data_dir,
        {"stream_mode": "async_edit", "correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _hard_contradiction_llm,
        post_handler=lambda _t: (_ for _ in ()).throw(RuntimeError("PluginHostUnsupported")),
    )

    RemotePluginContext = type(
        "RemotePluginContext",
        (),
        {
            "plugin_id": base_ctx.plugin_id,
            "state": base_ctx.state,
            "llm": base_ctx.llm,
            "get_config": base_ctx.get_config,
            "redact_text": base_ctx.redact_text,
            "fork_origin": base_ctx.fork_origin,
            "in_delegated_child": base_ctx.in_delegated_child,
            "session_source": base_ctx.session_source,
            "post_message": base_ctx.post_message,
        },
    )
    remote_ctx = RemotePluginContext()

    caplog.set_level(logging.WARNING, logger=LOGGER_NAME)
    rt = ReflexionRuntime(remote_ctx)
    try:
        _drive_async_edit_turn(rt, turn_id="t-host-1", platform="telegram")
        _drive_async_edit_turn(rt, turn_id="t-host-2", platform="telegram")
        rt.on_session_finalize(session_id="sess-1")
    finally:
        rt.close()

    assert base_ctx.posted == []
    assert sorted(c["purpose"] for c in base_ctx.seen_llm_calls) == sorted(
        [
            PURPOSE_TIER2_VERIFY,
            PURPOSE_REFLECT_ONLY,
            PURPOSE_TIER2_VERIFY,
            PURPOSE_REFLECT_ONLY,
        ]
    )
    host_warnings = [
        r for r in caplog.records if ASYNC_EDIT_HOST_ISOLATION_UNSUPPORTED in r.getMessage()
    ]
    assert len(host_warnings) == 1
    events = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=10)
    assert len(events) == 2
    assert all(ev["outcome"] == OUTCOME_REFLECTED_ONLY for ev in events)
    assert all(ASYNC_FOLLOWUP_UNAVAILABLE in ev["codes"] for ev in events)


def test_async_reflector_10s_budget_not_starved_by_4500ms_verifier_or_foreground_hook_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """10s async_reflector_timeout_ms receives full budget after 4.5s verifier despite 8s hook timeout."""
    import config as config_mod
    import runtime as runtime_mod

    data_dir = tmp_path / "data"
    # Tighten foreground hook_callback_timeout to 8.0s (foreground effective_budget_ms() == 4000ms!).
    monkeypatch.setattr(
        config_mod,
        "_load_readonly_host_config",
        lambda: {"plugins": {"hook_callback_timeout": 8.0}},
    )

    real_perf_ns = time.perf_counter_ns
    clock_offset_ns = {"delta": 0}
    monkeypatch.setattr(
        runtime_mod.time,
        "perf_counter_ns",
        lambda: real_perf_ns() + clock_offset_ns["delta"],
    )

    seen_timeouts_s: dict[str, float] = {}

    def _timed_llm(**kwargs: Any) -> dict[str, Any]:
        purpose = str(kwargs.get("purpose") or "")
        seen_timeouts_s[purpose] = float(kwargs.get("timeout") or 0.0)
        if purpose == PURPOSE_TIER2_VERIFY:
            # Simulate a 4.5s verifier execution without slowing down the test suite.
            clock_offset_ns["delta"] += 4_500_000_000
        return _hard_contradiction_llm(**kwargs)

    ctx = _MockRuntimeCtx(
        data_dir,
        {
            "stream_mode": "async_edit",
            "total_budget_ms": 12000,
            "verifier_timeout_ms": 6000,
            "async_reflector_timeout_ms": 10000,
            "correction_followup_delay_ms": 0,
            "kpi_log_interval_turns": 0,
        },
        _timed_llm,
    )
    rt = ReflexionRuntime(ctx)
    try:
        # Confirm foreground effective_budget_ms would indeed have been clamped to 4000ms (< 4500ms!).
        cached = rt._cfg_cache.get(ctx, data_dir)
        assert cached.effective_budget_ms() == 4000

        _drive_async_edit_turn(rt, turn_id="t-bg-budget", platform="telegram")
        rt.on_session_finalize(session_id="sess-1")
    finally:
        rt.close()

    # Background budget = 6000 + 10000*1 + 1000 = 17000ms -> after 4500ms verifier, remaining = 12500ms,
    # so reflector receives its full 10.0s async_reflector_timeout_ms deadline and patches cleanly!
    assert seen_timeouts_s[PURPOSE_REFLECT_PATCH] == pytest.approx(10.0, abs=0.05)
    assert len(ctx.posted) == 1
    ev = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
    assert ev["outcome"] == OUTCOME_PATCHED
    assert ASYNC_FOLLOWUP_DIRECT in ev["codes"]


def test_persistent_session_uninvoked_post_delivery_watchdog_and_inflight_grace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Persistent sessions settle uninvoked post-delivery via watchdog while protecting slow sends."""
    import async_delivery as ad_mod
    import runtime as runtime_mod

    monkeypatch.setattr(ad_mod, "POST_DELIVERY_WAIT_S", 0.10)
    monkeypatch.setattr(runtime_mod, "POST_DELIVERY_WAIT_S", 0.10)
    monkeypatch.setattr(ad_mod, "POST_DELIVERY_INFLIGHT_GRACE_S", 0.35)
    monkeypatch.setattr(runtime_mod, "POST_DELIVERY_INFLIGHT_GRACE_S", 0.35)

    # 1. Persistent session (NO on_session_finalize, NO close): uninvoked _deliver settles via watchdog.
    data_dir = tmp_path / "data_watchdog"
    adapter = _RealisticAdapter()
    session_key = "tg:persistent-drop"
    adapter._active_sessions[session_key] = types.SimpleNamespace(_hermes_run_generation=1)
    sent_followups = _install_fake_gateway_seams(
        monkeypatch,
        adapter=adapter,
        session_key=session_key,
        turn_event=types.SimpleNamespace(_hermes_run_generation=1),
    )
    ctx = _MockRuntimeCtx(
        data_dir,
        {"stream_mode": "async_edit", "correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _hard_contradiction_llm,
    )
    rt = ReflexionRuntime(ctx)
    try:
        _drive_async_edit_turn(rt, turn_id="t-watchdog-persistent", platform="telegram")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            events = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=5)
            if events:
                break
            time.sleep(0.02)
        events = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=5)
        assert len(events) == 1
        assert events[0]["outcome"] == OUTCOME_REFLECTED_ONLY
        assert ASYNC_FOLLOWUP_SEND_FAILED in events[0]["codes"]
        assert sent_followups == []
        assert rt._pending_tickets == {}

        # 2. Slow in-flight _deliver at POST_DELIVERY_WAIT_S receives grace and settles OUTCOME_PATCHED.
        slow_key = "tg:slow-post"
        adapter._active_sessions[slow_key] = types.SimpleNamespace(_hermes_run_generation=2)
        fake_sc = sys.modules["gateway.session_context"]
        fake_sc.bound_session_key = lambda: slow_key  # type: ignore[attr-defined]
        fake_sc._SESSION_TURN_EVENT.set(types.SimpleNamespace(_hermes_run_generation=2))  # type: ignore[attr-defined]
        fake_gwpm = sys.modules["gateway.plugin_messages"]
        orig_post = fake_gwpm.post  # type: ignore[attr-defined]

        async def _slow_post(target: Any, text: str, *, plugin_id: str) -> dict[str, Any]:
            await asyncio.sleep(0.16)  # > 0.10s POST_DELIVERY_WAIT_S, < 0.10 + 0.35s grace
            return await orig_post(target, text, plugin_id=plugin_id)

        fake_gwpm.post = _slow_post  # type: ignore[attr-defined]
        _drive_async_edit_turn(rt, turn_id="t-slow-inflight", platform="telegram")
        _wait_for_patch_ready(rt)
        cb_slow = adapter.pop_post_delivery_callback(slow_key, generation=2)
        assert cb_slow is not None
        asyncio.run(cb_slow())

        events_after_slow = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=5)
        assert len(events_after_slow) == 2
        assert events_after_slow[-1]["outcome"] == OUTCOME_PATCHED
        assert ASYNC_FOLLOWUP_POST_DELIVERY in events_after_slow[-1]["codes"]
        assert len(sent_followups) == 1

        # 3. Cancelled in-flight post-delivery send (asyncio.CancelledError) settles ticket cleanly.
        cancel_key = "tg:cancelled"
        adapter._active_sessions[cancel_key] = types.SimpleNamespace(_hermes_run_generation=3)
        fake_sc.bound_session_key = lambda: cancel_key  # type: ignore[attr-defined]
        fake_sc._SESSION_TURN_EVENT.set(types.SimpleNamespace(_hermes_run_generation=3))  # type: ignore[attr-defined]

        _drive_async_edit_turn(rt, turn_id="t-cancelled-deliver", platform="telegram")
        _wait_for_patch_ready(rt)
        cb_cancel = adapter.pop_post_delivery_callback(cancel_key, generation=3)
        assert cb_cancel is not None

        async def _cancel_runner() -> None:
            task = asyncio.create_task(cb_cancel())
            await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(_cancel_runner())
        rt.on_session_finalize(session_id="sess-1")

        events_final = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=10)
        assert len(events_final) == 3
        assert events_final[-1]["outcome"] == OUTCOME_REFLECTED_ONLY
        assert ASYNC_FOLLOWUP_SEND_FAILED in events_final[-1]["codes"]
        assert verify_kpi_partition(TelemetryManager(data_dir).read_snapshot()["kpis"]) is True
    finally:
        rt.close()


def test_close_cancels_timers_and_queued_futures_without_post_after_unload_and_finalize_scopes_sessions(
    tmp_path: Path,
) -> None:
    """Verify close() settles queued/in-flight turns & timers with 0 post-unload sends and session scope."""
    import threading

    # 1. Multi-session isolation: on_session_finalize(session_id="sess-A") MUST NOT cancel "sess-B" timer!
    data_dir_iso = tmp_path / "data_session_iso"
    ctx_iso = _MockRuntimeCtx(
        data_dir_iso,
        {"stream_mode": "async_edit", "correction_followup_delay_ms": 140, "kpi_log_interval_turns": 0},
        _hard_contradiction_llm,
    )
    rt_iso = ReflexionRuntime(ctx_iso)
    try:
        _drive_async_edit_turn(rt_iso, turn_id="t-sess-b", session_id="sess-B", platform="telegram")
        deadline = time.monotonic() + 2.0
        while not rt_iso._pending_tickets and time.monotonic() < deadline:
            time.sleep(0.01)
        # Finalizing unrelated sess-A leaves sess-B's 140ms direct timer intact to deliver!
        rt_iso.on_session_finalize(session_id="sess-A")
        rt_iso.on_session_finalize(session_id="sess-B")
        assert len(ctx_iso.posted) == 1
        ev_b = read_jsonl_tail(data_dir_iso / "telemetry.jsonl", limit=5)
        assert len(ev_b) == 1
        assert ev_b[0]["outcome"] == OUTCOME_PATCHED
    finally:
        rt_iso.close()

    # 2. Long pending direct Timer (20s) cancelled immediately by close() -> settles reflected_only, 0 posts.
    data_dir_timer = tmp_path / "data_timer_close"
    ctx_timer = _MockRuntimeCtx(
        data_dir_timer,
        {"stream_mode": "async_edit", "correction_followup_delay_ms": 20000, "kpi_log_interval_turns": 0},
        _hard_contradiction_llm,
    )
    rt_timer = ReflexionRuntime(ctx_timer)
    _drive_async_edit_turn(rt_timer, turn_id="t-20s-timer", platform="telegram")
    deadline = time.monotonic() + 2.0
    while len(ctx_timer.seen_llm_calls) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.03)
    t_close = time.monotonic()
    rt_timer.close()
    assert (time.monotonic() - t_close) < 1.0
    assert ctx_timer.posted == []
    snap_timer = TelemetryManager(data_dir_timer).read_snapshot()
    assert verify_kpi_partition(snap_timer["kpis"]) is True
    assert snap_timer["kpis"]["turns_seen"] == 1
    assert snap_timer["kpis"]["reflected_only"] == 1

    # 3. 4 concurrent turns submitted (> ASYNC_AUDIT_MAX_WORKERS=2) with delay_ms=0 + close() mid-flight:
    #    - queued turns cancelled via cancel_futures=True still settle kpi_committed=True
    #    - in-flight turns waking after close() NEVER invoke ctx.post_message after unload!
    data_dir_burst = tmp_path / "data_burst_close"
    entered_workers = threading.Semaphore(0)
    release_workers = threading.Event()

    def _blocking_llm(**kw: Any) -> dict[str, Any]:
        entered_workers.release()
        release_workers.wait(timeout=2.0)
        return _hard_contradiction_llm(**kw)

    ctx_burst = _MockRuntimeCtx(
        data_dir_burst,
        {"stream_mode": "async_edit", "correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _blocking_llm,
    )
    rt_burst = ReflexionRuntime(ctx_burst)
    for idx in range(4):
        _drive_async_edit_turn(rt_burst, turn_id=f"t-burst-{idx}", session_id=f"s-{idx}", platform="telegram")

    # Wait until both worker threads enter _blocking_llm (leaving 2 futures queued in executor).
    assert entered_workers.acquire(timeout=2.0)
    assert entered_workers.acquire(timeout=2.0)
    rt_burst.close()
    release_workers.set()
    time.sleep(0.10)

    # Zero post-unload sends, and all 4 turns settled cleanly in closed KPI partition!
    assert ctx_burst.posted == []
    snap_burst = TelemetryManager(data_dir_burst).read_snapshot()
    assert verify_kpi_partition(snap_burst["kpis"]) is True
    assert snap_burst["kpis"]["turns_seen"] == 4


# ---------------------------------------------------------------------------
# v0.2.0 Inline Reply Edit, Persist Rewrite, Dual-Latch & Effective Mode Suite
# ---------------------------------------------------------------------------


def _parse_manifest_config_defaults(manifest_path: Path) -> dict[str, Any]:
    """Extract ``config_schema.<key>.default`` from ``plugin.yaml`` without requiring PyYAML."""
    import ast

    raw_text = manifest_path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore[import-untyped]

        loaded = yaml.safe_load(raw_text)
        return {k: v["default"] for k, v in loaded["config_schema"].items()}
    except ImportError:
        pass

    defaults: dict[str, Any] = {}
    in_schema = False
    current_key: str | None = None
    for raw_line in raw_text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        if not raw_line.startswith(" "):
            in_schema = raw_line.strip() == "config_schema:"
            current_key = None
            continue
        if not in_schema:
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        stripped = raw_line.strip()
        if indent == 2 and stripped.endswith(":"):
            current_key = stripped[:-1]
        elif indent == 4 and current_key is not None and stripped.startswith("default:"):
            raw_val = stripped[len("default:") :].strip()
            if raw_val in ("true", "false"):
                defaults[current_key] = raw_val == "true"
            elif raw_val.startswith(('"', "'")):
                defaults[current_key] = ast.literal_eval(raw_val)
            else:
                try:
                    defaults[current_key] = int(raw_val)
                except ValueError:
                    try:
                        defaults[current_key] = float(raw_val)
                    except ValueError:
                        defaults[current_key] = raw_val
    return defaults


def test_zero_config_default_stream_mode_and_plugin_yaml_parity() -> None:
    """DEFAULT_STREAM_MODE == 'async_edit' and plugin.yaml keeps all 25 settings in exact parity."""
    import dataclasses

    assert DEFAULT_STREAM_MODE == "async_edit"
    default_cfg = ReflexionConfig()
    assert default_cfg.stream_mode == "async_edit"
    assert default_cfg.verify_turn_grounding is True
    assert default_cfg.prior_tool_grounding_turns == 2

    manifest_path = Path(__file__).resolve().parents[1] / "plugin.yaml"
    schema_defaults = _parse_manifest_config_defaults(manifest_path)
    assert schema_defaults["stream_mode"] == "async_edit"
    assert schema_defaults["verify_turn_grounding"] is True
    assert schema_defaults["prior_tool_grounding_turns"] == 2

    cfg_fields = {f.name: getattr(default_cfg, f.name) for f in dataclasses.fields(ReflexionConfig)}
    assert len(cfg_fields) == 25
    assert set(schema_defaults.keys()) == set(cfg_fields.keys())
    for field_name, field_default in cfg_fields.items():
        assert schema_defaults[field_name] == field_default, f"mismatch on {field_name}"


def test_strip_correction_marker_end_anchoring_and_idempotency() -> None:
    """strip_correction_marker strips trailing/standalone markers strictly at \\Z without mid-text loss."""
    base = "Cluster check shows 12 healthy nodes.\n\nParagraph two stays intact."
    for suffix in (
        "\n\n♻️ corrected",
        "\n\n♻️ corrected in 2300ms",
        "\n♻️ *(corrected in 2300ms)*",
        "\n♻️ *(corrected)*",
        "\r\n\r\n♻ corrected in 42ms  ",
        "\n\n♻️ corrected\n\n♻️ corrected in 950ms",
    ):
        marked = base + suffix
        stripped = strip_correction_marker(marked)
        assert stripped == base
        assert strip_correction_marker(stripped) == base

    # Standalone whole-string markers strip to empty string
    assert strip_correction_marker("♻️ corrected") == ""
    assert strip_correction_marker("  ♻️ corrected in 1800ms  ") == ""
    assert strip_correction_marker("♻️ *(corrected in 420ms)*") == ""

    # Mid-response mentions of ♻️ corrected MUST NEVER be stripped!
    mid_prose = (
        "Hermes appends `♻️ corrected in 2300ms` at the end of edited bubbles.\n\n"
        "♻️ corrected\n\n"
        "That trailing line above is followed by this concluding explanation."
    )
    assert strip_correction_marker(mid_prose) == mid_prose


def test_effective_stream_mode_auto_degrades_cli_oneshot_and_gatewayless_hermes_ctx(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Classic CLI (_cli_ref), oneshot, and gateway-less hermes_cli PluginContext degrade to reconcile."""
    cfg = ReflexionConfig()  # default stream_mode == "async_edit"
    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)

    # 1. Classic interactive CLI (_cli_ref is present) -> reconcile
    cli_ctx = types.SimpleNamespace(
        _manager=types.SimpleNamespace(_cli_ref=object()),
        session_source=lambda: "cli",
    )
    assert effective_stream_mode(cli_ctx, cfg, platform="cli") == "reconcile"

    # 2. One-shot CLI (session_source == "oneshot" or HERMES_SINGLE_QUERY_SESSION == "1") -> reconcile
    oneshot_ctx = types.SimpleNamespace(
        _manager=types.SimpleNamespace(_cli_ref=None),
        session_source=lambda: "oneshot",
    )
    assert effective_stream_mode(oneshot_ctx, cfg, platform="cli") == "reconcile"

    env_ctx = types.SimpleNamespace(
        _manager=types.SimpleNamespace(_cli_ref=None),
        session_source=lambda: "gateway",
    )
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")
    assert effective_stream_mode(env_ctx, cfg, platform="cli") == "reconcile"
    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)

    # 3. Non-deliverable platforms stay async_edit (0ms foreground + background reflect_only)
    for nd_plat in ("cron", "api_server", "subagent", "headless"):
        assert effective_stream_mode(cli_ctx, cfg, platform=nd_plat) == "async_edit"

    # 4. Real hermes_cli.* PluginContext: without live GatewayRunner -> reconcile; with live -> async_edit
    FakeHermesCtx = type(
        "PluginContext",
        (),
        {
            "__module__": "hermes_cli.plugins_context",
            "session_source": lambda self: "gateway",
        },
    )
    hermes_ctx = FakeHermesCtx()

    fake_gwrun = types.ModuleType("gateway.run")
    fake_gwrun._gateway_runner_ref = lambda: None  # type: ignore[attr-defined]
    fake_sc = types.ModuleType("gateway.session_context")
    fake_sc.bound_session_key = lambda: ""  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "gateway.run", fake_gwrun)
    monkeypatch.setitem(sys.modules, "gateway.session_context", fake_sc)
    assert effective_stream_mode(hermes_ctx, cfg, platform="telegram") == "reconcile"

    fake_gwrun._gateway_runner_ref = lambda: types.SimpleNamespace(_running=True, _gateway_loop=None)  # type: ignore[attr-defined]
    assert effective_stream_mode(hermes_ctx, cfg, platform="telegram") == "async_edit"

    # 5. End-to-end degraded classic CLI turn with default config patches synchronously in foreground
    #    and preserves on_pre_verify coding nudges without spawning background follow-up jobs!
    data_dir = tmp_path / "data_cli_degraded"
    ctx = _MockRuntimeCtx(
        data_dir,
        {"kpi_log_interval_turns": 0},  # zero-config stream_mode ("async_edit")
        _hard_contradiction_llm,
    )
    ctx._manager._cli_ref = object()  # type: ignore[attr-defined]
    rt = ReflexionRuntime(ctx)
    try:
        rt.on_pre_llm_call(
            session_id="s-cli-deg",
            turn_id="t-cli-deg",
            user_message="Run tests and report node count",
            platform="cli",
        )
        rt.on_post_tool_call(
            tool_name="terminal",
            args={"command": "pytest -q"},
            result='{"exit_code": 1, "output": "1 failed"}',
            session_id="s-cli-deg",
            turn_id="t-cli-deg",
            status="error",
        )
        nudge = rt.on_pre_verify(
            session_id="s-cli-deg",
            platform="cli",
            coding=True,
            attempt=0,
            final_response="All tests passed!",
        )
        assert nudge is not None
        assert nudge["action"] == "continue"

        rt.on_post_tool_call(
            tool_name="terminal",
            args={"command": "pytest -q"},
            result='{"exit_code": 0, "output": "12 healthy nodes"}',
            session_id="s-cli-deg",
            turn_id="t-cli-deg",
            status="ok",
        )
        fg_out = rt.on_transform_llm_output(
            response_text="Cluster check shows 99 healthy nodes.",
            session_id="s-cli-deg",
            turn_id="t-cli-deg",
            platform="cli",
        )
        assert fg_out == "Cluster check shows 12 healthy nodes."
        rt.on_post_llm_call(
            session_id="s-cli-deg",
            turn_id="t-cli-deg",
            assistant_response=fg_out,
            platform="cli",
        )
        rt.on_session_end(session_id="s-cli-deg", turn_id="t-cli-deg", completed=True)
        assert rt._async_executor is None
        assert ctx.posted == []
    finally:
        rt.close()


def test_dual_latch_post_delivery_nonblocking_callback_under_50ms_during_500ms_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Post-delivery callback returns in <50ms while _audit_job sleeps 500ms, then edits on live loop."""
    import threading

    data_dir = tmp_path / "data_dual_latch"
    adapter = _RealisticAdapter()
    session_key = "tg:fast-release"
    adapter._active_sessions[session_key] = types.SimpleNamespace(_hermes_run_generation=1)

    gw_loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=gw_loop.run_forever, daemon=True)
    loop_thread.start()

    persisted_calls: list[tuple[str, str, dict[str, Any]]] = []
    edited_calls: list[tuple[str, str, dict[str, Any]]] = []

    sent_followups = _install_fake_gateway_seams(
        monkeypatch,
        adapter=adapter,
        session_key=session_key,
        turn_event=types.SimpleNamespace(_hermes_run_generation=1),
    )
    sys.modules["gateway.run"]._gateway_runner_ref = lambda: types.SimpleNamespace(  # type: ignore[attr-defined]
        _running=True,
        _gateway_loop=gw_loop,
    )

    async def _fake_gw_edit_reply(
        runner: Any,
        target: Any,
        turn_id: str,
        text: str,
        *,
        session_key: str = "",
        plugin_id: str = "",
    ) -> dict[str, Any]:
        del runner, target
        edited_calls.append((turn_id, text, {"session_key": session_key, "plugin_id": plugin_id}))
        return {"ok": True, "edited": True, "all_edited": True, "partial": False, "segment_ids": ["seg-1"]}

    sys.modules["gateway.plugin_messages"].edit_reply = _fake_gw_edit_reply  # type: ignore[attr-defined]

    def _slow_500ms_llm(**kwargs: Any) -> dict[str, Any]:
        if kwargs.get("purpose") == PURPOSE_TIER2_VERIFY:
            time.sleep(0.50)
        return _hard_contradiction_llm(**kwargs)

    ctx = _MockRuntimeCtx(
        data_dir,
        {"correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _slow_500ms_llm,
    )

    def _update_msg(
        turn_id: str,
        text: str,
        *,
        session_key: str = "",
        session_id: str = "",
    ) -> dict[str, Any]:
        persisted_calls.append((turn_id, text, {"session_key": session_key, "session_id": session_id}))
        return {"ok": True, "updated": True, "already_corrected": False, "row_id": 101}

    ctx.update_assistant_message = _update_msg  # type: ignore[attr-defined]
    rt = ReflexionRuntime(ctx)
    try:
        _drive_async_edit_turn(rt, turn_id="t-dual-latch", session_id="sess-dl", platform="telegram")

        # Main reply finishes immediately (~10ms) while _audit_job is sleeping for 500ms!
        popped_cb = adapter.pop_post_delivery_callback(session_key, generation=1)
        assert popped_cb is not None
        t0 = time.perf_counter()
        fut_cb = asyncio.run_coroutine_threadsafe(popped_cb(), gw_loop)
        fut_cb.result(timeout=1.0)
        cb_elapsed_ms = (time.perf_counter() - t0) * 1000.0

        # P0-2 invariant: callback MUST release _active_sessions in < 50ms (never awaiting LLM)!
        assert cb_elapsed_ms < 50.0, f"post-delivery callback blocked for {cb_elapsed_ms:.2f}ms!"
        assert edited_calls == []

        # Once _audit_job finishes (~500ms), Case B dispatches onto gw_loop and edits in place!
        rt.on_session_finalize(session_id="sess-dl")
        assert len(persisted_calls) == 1
        assert persisted_calls[0] == (
            "t-dual-latch",
            "Cluster check shows 12 healthy nodes.",
            {"session_key": session_key, "session_id": "sess-dl"},
        )
        assert len(edited_calls) == 1
        assert edited_calls[0][0] == "t-dual-latch"
        assert edited_calls[0][1].startswith("Cluster check shows 12 healthy nodes.\n\n♻️ corrected in ")
        assert sent_followups == []
        assert ctx.posted == []

        ev = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
        assert ev["outcome"] == OUTCOME_PATCHED
        assert ASYNC_EDIT_PERSISTED in ev["codes"]
        assert ASYNC_EDIT_IN_PLACE in ev["codes"]
    finally:
        rt.close()
        gw_loop.call_soon_threadsafe(gw_loop.stop)
        loop_thread.join(timeout=1.0)
        gw_loop.close()


def test_patched_inline_edit_persists_clean_full_rewrite_and_edits_full_body_never_minimal_note(
    tmp_path: Path,
) -> None:
    """In-place edit ALWAYS writes full patched_response (+ marker) even when correction_scope='minimal'."""
    data_dir = tmp_path / "data_full_vs_minimal"
    multi_para_draft = (
        "Summary paragraph: deployment finished across region us-east.\n\n"
        "Metrics paragraph: kubectl reported 99 healthy nodes and 0 failed pods."
    )
    multi_para_patched = (
        "Summary paragraph: deployment finished across region us-east.\n\n"
        "Metrics paragraph: kubectl reported 12 healthy nodes and 0 failed pods."
    )
    one_line_note = "kubectl reported 12 healthy nodes (not 99)."

    def _multi_para_llm(**kwargs: Any) -> dict[str, Any]:
        if kwargs.get("purpose") == PURPOSE_TIER2_VERIFY:
            return _hard_contradiction_llm(**kwargs)
        return {
            "parsed": {
                "reflection_lesson": "Preserve all paragraphs while fixing contradicted node counts.",
                "patched_response": f"{multi_para_patched}\n\n♻️ corrected in 9999ms",
                "corrections": [one_line_note],
            },
            "text": "",
            "usage": {"total_tokens": 500},
        }

    persisted: list[tuple[str, str]] = []
    edited: list[tuple[str, str]] = []

    ctx = _MockRuntimeCtx(
        data_dir,
        {
            "stream_mode": "async_edit",
            "correction_scope": "minimal",
            "correction_followup_delay_ms": 0,
            "kpi_log_interval_turns": 0,
        },
        _multi_para_llm,
    )
    # Use 2-arg stubs to also verify call_with_supported_kwargs fallback for simple stubs!
    ctx.update_assistant_message = lambda tid, txt: (  # type: ignore[attr-defined]
        persisted.append((tid, txt)) or {"ok": True, "updated": True, "already_corrected": False}
    )
    ctx.edit_reply = lambda tid, txt: (  # type: ignore[attr-defined]
        edited.append((tid, txt)) or {"ok": True, "edited": True, "all_edited": True, "partial": False}
    )

    rt = ReflexionRuntime(ctx)
    try:
        _drive_async_edit_turn(rt, turn_id="t-full-edit", draft=multi_para_draft, platform="telegram")
        rt.on_session_finalize(session_id="sess-1")
    finally:
        rt.close()

    # 1. state.db persist receives FULL marker-stripped patched_response (zero ♻️ marker!)
    assert persisted == [("t-full-edit", multi_para_patched)]
    assert "♻️" not in persisted[0][1]

    # 2. edit_reply receives FULL multi-paragraph patched_response + trailing marker (never 1-line note!)
    assert len(edited) == 1
    assert edited[0][0] == "t-full-edit"
    assert edited[0][1].startswith(multi_para_patched + "\n\n♻️ corrected in ")
    assert edited[0][1].count("♻️") == 1
    assert one_line_note not in edited[0][1]
    assert ctx.posted == []

    ev = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
    assert ev["outcome"] == OUTCOME_PATCHED
    assert ASYNC_EDIT_PERSISTED in ev["codes"]
    assert ASYNC_EDIT_IN_PLACE in ev["codes"]


def test_edit_unsupported_refused_and_partial_multisegment_fallback_semantics(
    tmp_path: Path,
) -> None:
    """edit_unsupported/edit_refused fall back to follow-up; partial=True forces minimal scope."""
    data_dir = tmp_path / "data_fallbacks"
    full_draft = (
        "First segment on screen reported 99 healthy nodes.\n\n"
        "Second segment details: all 99 nodes passed readiness probes."
    )
    full_patched = (
        "First segment already edited on screen with 12 healthy nodes.\n\n"
        "Second segment details: all 12 nodes passed readiness probes."
    )
    minimal_delta = "Cluster check shows 12 healthy nodes (not 99)."

    def _llm(**kwargs: Any) -> dict[str, Any]:
        if kwargs.get("purpose") == PURPOSE_TIER2_VERIFY:
            return _hard_contradiction_llm(**kwargs)
        return {
            "parsed": {
                "reflection_lesson": "Verify node counts against kubectl output.",
                "patched_response": full_patched,
                "corrections": [minimal_delta],
            },
            "text": "",
            "usage": {"total_tokens": 420},
        }

    edit_mode = {"err": "edit_unsupported", "partial": False}
    persisted: list[str] = []

    ctx = _MockRuntimeCtx(
        data_dir,
        {
            "stream_mode": "async_edit",
            "correction_scope": "minimal",
            "correction_followup_delay_ms": 0,
            "kpi_log_interval_turns": 0,
        },
        _llm,
    )
    ctx.update_assistant_message = lambda _tid, txt, **_kw: (  # type: ignore[attr-defined]
        persisted.append(txt) or {"ok": True, "updated": True, "already_corrected": False}
    )
    ctx.edit_reply = lambda _tid, _txt, **_kw: {  # type: ignore[attr-defined]
        "ok": False,
        "edited": bool(edit_mode["partial"]),
        "all_edited": False,
        "partial": bool(edit_mode["partial"]),
        "error": str(edit_mode["err"]),
    }

    rt = ReflexionRuntime(ctx)
    try:
        # 1. edit_unsupported (e.g. Signal / Local TUI) -> persists full clean text + minimal follow-up
        _drive_async_edit_turn(
            rt, turn_id="t-unsup", session_id="s-unsup", platform="signal", draft=full_draft
        )
        rt.on_session_finalize(session_id="s-unsup")

        # 2. edit_refused (e.g. WhatsApp >15m window) -> persists full clean text + minimal follow-up
        edit_mode["err"] = "edit_refused"
        _drive_async_edit_turn(
            rt, turn_id="t-refused", session_id="s-refused", platform="whatsapp", draft=full_draft
        )
        rt.on_session_finalize(session_id="s-refused")

        # 3. partial=True ("partial_edit_failed") with correction_scope="full" MUST force minimal delta!
        ctx._settings["correction_scope"] = "full"
        rt._cfg_cache.invalidate()
        edit_mode.update(err="partial_edit_failed", partial=True)
        _drive_async_edit_turn(
            rt, turn_id="t-partial", session_id="s-partial", platform="telegram", draft=full_draft
        )
        rt.on_session_finalize(session_id="s-partial")
    finally:
        rt.close()

    assert persisted == [full_patched, full_patched, full_patched]
    assert len(ctx.posted) == 3
    for follow in ctx.posted:
        assert minimal_delta in follow
        assert "First segment already edited on screen" not in follow

    events = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=10)
    assert len(events) == 3
    for ev in events:
        assert ev["outcome"] == OUTCOME_PATCHED
        assert ASYNC_EDIT_PERSISTED in ev["codes"]
        assert ASYNC_FOLLOWUP_DIRECT in ev["codes"]


def test_suppressed_gateway_reply_and_interrupted_session_end_suppress_ghost_followups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Post-delivery turn_not_found and on_session_end(interrupted/failed=True) prevent ghost bubbles."""
    import threading

    # 1. Post-delivery turn_not_found (gateway suppressed reply on interrupt or /new reset)
    data_dir_sup = tmp_path / "data_suppressed"
    adapter = _RealisticAdapter()
    session_key = "tg:suppressed"
    adapter._active_sessions[session_key] = types.SimpleNamespace(_hermes_run_generation=1)
    sent_followups = _install_fake_gateway_seams(
        monkeypatch,
        adapter=adapter,
        session_key=session_key,
        turn_event=types.SimpleNamespace(_hermes_run_generation=1),
    )

    async def _suppressed_edit_reply(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "edited": False,
            "all_edited": False,
            "partial": False,
            "error": "turn_not_found",
        }

    sys.modules["gateway.plugin_messages"].edit_reply = _suppressed_edit_reply  # type: ignore[attr-defined]

    ctx_sup = _MockRuntimeCtx(
        data_dir_sup,
        {"correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _hard_contradiction_llm,
    )
    ctx_sup.update_assistant_message = lambda _tid, _txt, **_kw: {  # type: ignore[attr-defined]
        "ok": True,
        "updated": True,
        "already_corrected": False,
    }
    rt_sup = ReflexionRuntime(ctx_sup)
    try:
        _drive_async_edit_turn(rt_sup, turn_id="t-sup", session_id="s-sup", platform="telegram")
        _wait_for_patch_ready(rt_sup)
        cb = adapter.pop_post_delivery_callback(session_key, generation=1)
        assert cb is not None
        asyncio.run(cb())

        assert sent_followups == []
        assert ctx_sup.posted == []
        ev_sup = read_jsonl_tail(data_dir_sup / "telemetry.jsonl", limit=1)[-1]
        assert ev_sup["outcome"] == OUTCOME_REFLECTED_ONLY
        assert ASYNC_FOLLOWUP_UNAVAILABLE in ev_sup["codes"]
        assert ASYNC_EDIT_PERSISTED in ev_sup["codes"]
    finally:
        rt_sup.close()

    # 2. on_session_end(interrupted=True) after on_post_llm_call aborts ticket before DB/chat touch
    data_dir_int = tmp_path / "data_interrupted"
    release_llm = threading.Event()
    entered_llm = threading.Event()
    db_writes: list[str] = []
    edits: list[str] = []

    def _gated_llm(**kwargs: Any) -> dict[str, Any]:
        entered_llm.set()
        release_llm.wait(timeout=2.0)
        return _hard_contradiction_llm(**kwargs)

    ctx_int = _MockRuntimeCtx(
        data_dir_int,
        {"correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _gated_llm,
    )
    ctx_int.update_assistant_message = lambda _tid, txt, **_kw: (  # type: ignore[attr-defined]
        db_writes.append(txt) or {"ok": True, "updated": True, "already_corrected": False}
    )
    ctx_int.edit_reply = lambda _tid, txt, **_kw: (  # type: ignore[attr-defined]
        edits.append(txt) or {"ok": True, "edited": True, "all_edited": True}
    )
    rt_int = ReflexionRuntime(ctx_int)
    try:
        rt_int.on_pre_llm_call(
            session_id="s-int",
            turn_id="t-int",
            user_message="How many healthy nodes?",
            platform="telegram",
        )
        rt_int.on_post_tool_call(
            tool_name="terminal",
            args={"command": "kubectl get nodes"},
            result='{"exit_code": 0, "output": "12 healthy nodes"}',
            session_id="s-int",
            turn_id="t-int",
            status="ok",
        )
        assert (
            rt_int.on_transform_llm_output(
                response_text="Cluster check shows 99 healthy nodes.",
                session_id="s-int",
                turn_id="t-int",
                platform="telegram",
            )
            is None
        )
        rt_int.on_post_llm_call(
            session_id="s-int",
            turn_id="t-int",
            assistant_response="Cluster check shows 99 healthy nodes.",
            platform="telegram",
        )
        assert entered_llm.wait(timeout=2.0)
        rt_int.on_session_end(session_id="s-int", turn_id="t-int", completed=False, interrupted=True)
        release_llm.set()
        rt_int.on_session_finalize(session_id="s-int")
    finally:
        rt_int.close()

    assert db_writes == []
    assert edits == []
    assert ctx_int.posted == []
    ev_int = read_jsonl_tail(data_dir_int / "telemetry.jsonl", limit=1)[-1]
    assert ev_int["outcome"] == OUTCOME_REFLECTED_ONLY
    assert ASYNC_FOLLOWUP_UNAVAILABLE in ev_int["codes"]


def test_turn_n_plus_1_overlap_allows_inplace_edit_but_suppresses_freestanding_followup(
    tmp_path: Path,
) -> None:
    """When Turn N+1 starts in the session, Turn N edit_reply succeeds while post_message is suppressed."""
    import threading

    data_dir = tmp_path / "data_overlap"
    gate_t1 = threading.Event()
    entered_t1 = threading.Event()
    allow_edit = {"ok": True}
    edited_turns: list[str] = []

    def _overlap_llm(**kwargs: Any) -> dict[str, Any]:
        if not entered_t1.is_set():
            entered_t1.set()
            gate_t1.wait(timeout=2.0)
        return _hard_contradiction_llm(**kwargs)

    ctx = _MockRuntimeCtx(
        data_dir,
        {"correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _overlap_llm,
    )
    ctx.update_assistant_message = lambda _tid, _txt, **_kw: {  # type: ignore[attr-defined]
        "ok": True,
        "updated": True,
        "already_corrected": False,
    }

    def _edit_reply(tid: str, _txt: str, **_kw: Any) -> dict[str, Any]:
        if allow_edit["ok"]:
            edited_turns.append(tid)
            return {"ok": True, "edited": True, "all_edited": True, "partial": False}
        return {
            "ok": False,
            "edited": False,
            "all_edited": False,
            "partial": False,
            "error": "edit_unsupported",
        }

    ctx.edit_reply = _edit_reply  # type: ignore[attr-defined]
    rt = ReflexionRuntime(ctx)
    try:
        # Case 1: Turn 1 overlapped by Turn 2 on editable surface -> edit_reply("t-1") SUCCEEDS!
        _drive_async_edit_turn(rt, turn_id="t-1", session_id="sess-ov", platform="telegram")
        assert entered_t1.wait(timeout=2.0)
        rt.on_pre_llm_call(
            session_id="sess-ov",
            turn_id="t-2",
            user_message="Follow-up question",
            platform="telegram",
        )
        rt.on_session_end(session_id="sess-ov", turn_id="t-2", interrupted=True)
        gate_t1.set()
        rt.on_session_finalize(session_id="sess-ov")

        assert edited_turns == ["t-1"]
        assert ctx.posted == []

        # Case 2: Turn 3 overlapped by Turn 4 on non-editable surface -> post_message SUPPRESSED!
        allow_edit["ok"] = False
        gate_t1.clear()
        entered_t1.clear()
        _drive_async_edit_turn(rt, turn_id="t-3", session_id="sess-ov2", platform="signal")
        assert entered_t1.wait(timeout=2.0)
        rt.on_pre_llm_call(
            session_id="sess-ov2",
            turn_id="t-4",
            user_message="Another question before correction arrives",
            platform="signal",
        )
        rt.on_session_end(session_id="sess-ov2", turn_id="t-4", interrupted=True)
        gate_t1.set()
        rt.on_session_finalize(session_id="sess-ov2")

        assert ctx.posted == []
        events = [
            ev
            for ev in read_jsonl_tail(data_dir / "telemetry.jsonl", limit=10)
            if ev["outcome"] in (OUTCOME_PATCHED, OUTCOME_REFLECTED_ONLY)
        ]
        assert len(events) == 2
        assert events[0]["outcome"] == OUTCOME_PATCHED
        assert ASYNC_EDIT_IN_PLACE in events[0]["codes"]
        assert events[1]["outcome"] == OUTCOME_REFLECTED_ONLY
        assert ASYNC_FOLLOWUP_STALE in events[1]["codes"]
        assert ASYNC_EDIT_PERSISTED in events[1]["codes"]
    finally:
        rt.close()


def test_durable_idempotency_already_corrected_and_single_clock_staleness_gate(
    tmp_path: Path,
) -> None:
    """already_corrected=True skips double-edit; single-clock gate prevents state.db/chat divergence."""
    # 1. Durable idempotency: already_corrected=True -> 0 edits, 0 posts, ASYNC_EDIT_ALREADY_CORRECTED
    data_dir_idem = tmp_path / "data_idempotent"
    edit_attempts: list[str] = []
    ctx_idem = _MockRuntimeCtx(
        data_dir_idem,
        {"correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _hard_contradiction_llm,
    )
    ctx_idem.update_assistant_message = lambda _tid, _txt, **_kw: {  # type: ignore[attr-defined]
        "ok": True,
        "updated": False,
        "already_corrected": True,
        "row_id": 7,
    }
    ctx_idem.edit_reply = lambda tid, _txt, **_kw: (  # type: ignore[attr-defined]
        edit_attempts.append(tid) or {"ok": True, "edited": True, "all_edited": True}
    )
    rt_idem = ReflexionRuntime(ctx_idem)
    try:
        _drive_async_edit_turn(rt_idem, turn_id="t-idem", platform="telegram")
        rt_idem.on_session_finalize(session_id="sess-1")
    finally:
        rt_idem.close()

    assert edit_attempts == []
    assert ctx_idem.posted == []
    ev_idem = read_jsonl_tail(data_dir_idem / "telemetry.jsonl", limit=1)[-1]
    assert ev_idem["outcome"] == OUTCOME_REFLECTED_ONLY
    assert ASYNC_EDIT_ALREADY_CORRECTED in ev_idem["codes"]

    # 2. Single-clock staleness gate BEFORE update_assistant_message: expired turn NEVER mutates state.db!
    data_dir_stale = tmp_path / "data_stale_db_guard"
    stale_db_calls: list[str] = []

    def _expired_llm(**kwargs: Any) -> dict[str, Any]:
        if kwargs.get("purpose") == PURPOSE_REFLECT_PATCH:
            time.sleep(1.08)
        return _hard_contradiction_llm(**kwargs)

    ctx_stale = _MockRuntimeCtx(
        data_dir_stale,
        {
            "async_edit_max_age_ms": 1000,
            "correction_followup_delay_ms": 0,
            "kpi_log_interval_turns": 0,
        },
        _expired_llm,
    )
    ctx_stale.update_assistant_message = lambda tid, _txt, **_kw: (  # type: ignore[attr-defined]
        stale_db_calls.append(tid) or {"ok": True, "updated": True, "already_corrected": False}
    )
    rt_stale = ReflexionRuntime(ctx_stale)
    try:
        _drive_async_edit_turn(rt_stale, turn_id="t-stale-db", platform="telegram")
        rt_stale.on_session_finalize(session_id="sess-1")
    finally:
        rt_stale.close()

    assert stale_db_calls == []
    assert ctx_stale.posted == []
    ev_stale = read_jsonl_tail(data_dir_stale / "telemetry.jsonl", limit=1)[-1]
    assert ev_stale["outcome"] == OUTCOME_REFLECTED_ONLY
    assert ASYNC_FOLLOWUP_STALE in ev_stale["codes"]
    assert ASYNC_EDIT_PERSISTED not in ev_stale["codes"]


def test_patched_host_isolation_remote_context_rpc_edit_and_reconcile_display_marker_gate(
    tmp_path: Path,
) -> None:
    """Patched RemotePluginContext edits via RPC; reconcile appends marker ONLY when core patch active."""
    # 1. Patched RemotePluginContext (_methods includes edit_reply & update_assistant_message)
    data_dir_host = tmp_path / "data_patched_host"
    rpc_persisted: list[tuple[str, str, dict[str, Any]]] = []
    rpc_edited: list[tuple[str, str, dict[str, Any]]] = []

    base_ctx = _MockRuntimeCtx(
        data_dir_host,
        {"stream_mode": "async_edit", "correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _hard_contradiction_llm,
        post_handler=lambda _t: (_ for _ in ()).throw(RuntimeError("PluginHostUnsupported")),
    )

    PatchedRemoteCtx = type(
        "RemotePluginContext",
        (),
        {
            "_methods": {"edit_reply", "update_assistant_message", "get_config", "redact_text"},
            "plugin_id": base_ctx.plugin_id,
            "state": base_ctx.state,
            "llm": base_ctx.llm,
            "get_config": base_ctx.get_config,
            "redact_text": base_ctx.redact_text,
            "fork_origin": base_ctx.fork_origin,
            "in_delegated_child": base_ctx.in_delegated_child,
            "session_source": base_ctx.session_source,
            "post_message": base_ctx.post_message,
            "update_assistant_message": lambda self, tid, txt, **kw: (
                rpc_persisted.append((tid, txt, kw))
                or {"ok": True, "updated": True, "already_corrected": False}
            ),
            "edit_reply": lambda self, tid, txt, **kw: (
                rpc_edited.append((tid, txt, kw))
                or {"ok": True, "edited": True, "all_edited": True, "partial": False}
            ),
        },
    )
    remote_ctx = PatchedRemoteCtx()
    rt_host = ReflexionRuntime(remote_ctx)
    try:
        _drive_async_edit_turn(rt_host, turn_id="t-rpc-1", session_id="sess-rpc", platform="telegram")
        rt_host.on_session_finalize(session_id="sess-rpc")
    finally:
        rt_host.close()

    assert [c["purpose"] for c in base_ctx.seen_llm_calls] == [
        PURPOSE_TIER2_VERIFY,
        PURPOSE_REFLECT_PATCH,
    ]
    assert len(rpc_persisted) == 1
    assert rpc_persisted[0] == (
        "t-rpc-1",
        "Cluster check shows 12 healthy nodes.",
        {"session_id": "sess-rpc"},
    )
    assert len(rpc_edited) == 1
    assert rpc_edited[0][0] == "t-rpc-1"
    assert rpc_edited[0][1].startswith("Cluster check shows 12 healthy nodes.\n\n♻️ corrected in ")
    assert base_ctx.posted == []
    ev_host = read_jsonl_tail(data_dir_host / "telemetry.jsonl", limit=1)[-1]
    assert ev_host["outcome"] == OUTCOME_PATCHED
    assert ASYNC_EDIT_PERSISTED in ev_host["codes"]
    assert ASYNC_EDIT_IN_PLACE in ev_host["codes"]

    # 2. Task 6 reconcile marker: gated strictly on supports_persist_rewrite(ctx) and non-JSON/non-append_note
    data_dir_rec = tmp_path / "data_reconcile_marker"
    rec_ctx = _MockRuntimeCtx(
        data_dir_rec,
        {"stream_mode": "reconcile", "kpi_log_interval_turns": 0},
        _hard_contradiction_llm,
    )
    rt_rec = ReflexionRuntime(rec_ctx)
    try:
        # Unpatched host (no update_assistant_message) -> clean patched_text WITHOUT marker!
        rt_rec.on_pre_llm_call(
            session_id="s-rec",
            turn_id="t-rec-unpatched",
            user_message="How many healthy nodes?",
            platform="telegram",
        )
        rt_rec.on_post_tool_call(
            tool_name="terminal",
            args={"command": "kubectl get nodes"},
            result='{"exit_code": 0, "output": "12 healthy nodes"}',
            session_id="s-rec",
            turn_id="t-rec-unpatched",
            status="ok",
        )
        unpatched_out = rt_rec.on_transform_llm_output(
            response_text="Cluster check shows 99 healthy nodes.",
            session_id="s-rec",
            turn_id="t-rec-unpatched",
            platform="telegram",
        )
        assert unpatched_out == "Cluster check shows 12 healthy nodes."

        # Patched host (update_assistant_message present) -> returns patched_text + "\n\n♻️ corrected..."!
        rec_ctx.update_assistant_message = lambda *_a, **_kw: {"ok": True, "updated": True}  # type: ignore[attr-defined]
        rt_rec.on_pre_llm_call(
            session_id="s-rec",
            turn_id="t-rec-patched",
            user_message="How many healthy nodes?",
            platform="telegram",
        )
        rt_rec.on_post_tool_call(
            tool_name="terminal",
            args={"command": "kubectl get nodes"},
            result='{"exit_code": 0, "output": "12 healthy nodes"}',
            session_id="s-rec",
            turn_id="t-rec-patched",
            status="ok",
        )
        patched_out = rt_rec.on_transform_llm_output(
            response_text="Cluster check shows 99 healthy nodes.",
            session_id="s-rec",
            turn_id="t-rec-patched",
            platform="telegram",
        )
        assert patched_out is not None
        assert patched_out.startswith("Cluster check shows 12 healthy nodes.\n\n♻️ corrected in ")
        assert strip_correction_marker(patched_out) == "Cluster check shows 12 healthy nodes."
    finally:
        rt_rec.close()


def test_zero_pii_debug_logging_across_inline_edit_persist_and_refusals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """At DEBUG level, 0 raw chat_id, message_id, turn_id, session_id, session_key, or error strings leak."""
    data_dir = tmp_path / "data_zero_pii_debug"
    secret_chat = "+14155550199"
    secret_session_key = f"signal:{secret_chat}"
    secret_session_id = "sess_private_uuid_99881122"
    secret_turn_id = "turn_private_canary_774411"
    secret_msg_id = "msg_secret_id_553311"
    secret_error = f"HTTPSConnectionPool(host='signal.internal', chat='{secret_chat}', token='SECRET_TOK_99')"

    adapter = _RealisticAdapter()
    adapter._active_sessions[secret_session_key] = types.SimpleNamespace(_hermes_run_generation=1)
    _install_fake_gateway_seams(
        monkeypatch,
        adapter=adapter,
        session_key=secret_session_key,
        turn_event=types.SimpleNamespace(_hermes_run_generation=1),
        post_result={"ok": True, "message_id": secret_msg_id},
    )
    sys.modules["gateway.plugin_messages"].resolve = lambda _runner, **_kw: (  # type: ignore[attr-defined]
        types.SimpleNamespace(platform="signal", chat_id=secret_chat, adapter=adapter),
        None,
    )

    async def _leaky_edit_reply(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "edited": False,
            "all_edited": False,
            "partial": False,
            "message_id": secret_msg_id,
            "error": secret_error,
        }

    sys.modules["gateway.plugin_messages"].edit_reply = _leaky_edit_reply  # type: ignore[attr-defined]

    ctx = _MockRuntimeCtx(
        data_dir,
        {"correction_followup_delay_ms": 0, "kpi_log_interval_turns": 0},
        _hard_contradiction_llm,
    )
    ctx.update_assistant_message = lambda *_a, **_kw: {  # type: ignore[attr-defined]
        "ok": True,
        "updated": True,
        "already_corrected": False,
        "row_id": 987654321,
    }

    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    rt = ReflexionRuntime(ctx)
    try:
        _drive_async_edit_turn(
            rt,
            turn_id=secret_turn_id,
            session_id=secret_session_id,
            platform="signal",
        )
        _wait_for_patch_ready(rt)
        cb = adapter.pop_post_delivery_callback(secret_session_key, generation=1)
        assert cb is not None
        asyncio.run(cb())
    finally:
        rt.close()

    all_debug_logs = "\n".join(r.getMessage() for r in caplog.records)
    assert "event=async_edit_persist" in all_debug_logs
    assert "event=async_edit_fallback" in all_debug_logs
    assert "event=async_edit_followup" in all_debug_logs
    for canary in (
        secret_chat,
        "4155550199",
        secret_session_key,
        secret_session_id,
        secret_turn_id,
        secret_msg_id,
        "SECRET_TOK_99",
        "signal.internal",
        "987654321",
    ):
        assert canary not in all_debug_logs, f"PII canary {canary!r} leaked into DEBUG logs!"


def test_zero_tool_async_edit_inline_corrections_across_attached_memory_quote_and_prior_tool(
    tmp_path: Path,
) -> None:
    """Verify 0-tool async_edit edits contradictions on @file, <memory-context>, quotes, and prior_tool."""
    data_dir = tmp_path / "data_zero_tool_async_edit"
    persisted: list[tuple[str, str]] = []
    edited: list[tuple[str, str]] = []
    canary_secret = "CUSTOM_ASYNC_GROUNDING_SECRET_4455"

    def _grounding_async_llm(**kwargs: Any) -> dict[str, Any]:
        inp_list = kwargs.get("input") or []
        inp_text = str(inp_list[0].get("text") or "") if inp_list else ""
        assert canary_secret not in inp_text, "unredacted secret must never reach background worker LLM!"
        if kwargs.get("purpose") == PURPOSE_TIER2_VERIFY:
            return {
                "parsed": {
                    "flagged": True,
                    "issues": [
                        {
                            "code": EVIDENCE_CONTRADICTION,
                            "confidence": 0.96,
                            "evidence_ref": "G#1",
                            "fix_directive": "Match exact grounded value from [G#1].",
                        }
                    ],
                },
                "text": "",
                "usage": {"total_tokens": 120},
            }
        return {
            "parsed": {
                "reflection_lesson": "Always cross-check turn-start grounding blocks before replying.",
                "patched_response": "The grounded configuration binds port 9090.",
                "corrections": ["The grounded configuration binds port 9090."],
            },
            "text": "",
            "usage": {"total_tokens": 150},
        }

    ctx = _MockRuntimeCtx(
        data_dir,
        {
            "stream_mode": "async_edit",
            "correction_followup_delay_ms": 0,
            "kpi_log_interval_turns": 0,
        },
        _grounding_async_llm,
    )
    ctx.redact_text = lambda text, *, force=False: (  # type: ignore[method-assign]
        text.replace(canary_secret, "«redacted:custom»")
    )
    ctx.update_assistant_message = lambda tid, txt, **_kw: (  # type: ignore[attr-defined]
        persisted.append((tid, txt)) or {"ok": True, "updated": True, "already_corrected": False}
    )
    ctx.edit_reply = lambda tid, txt, **_kw: (  # type: ignore[attr-defined]
        edited.append((tid, txt)) or {"ok": True, "edited": True, "all_edited": True, "partial": False}
    )

    rt = ReflexionRuntime(ctx)
    try:
        # 1. Zero-tool `@file:` inline attached_context + short 4-char draft "8080" (P0-4 + async_edit!)
        at_msg = (
            "What port is in @file:config.yaml?\n\n"
            "--- Attached Context ---\n\n"
            f"📄 @file:config.yaml (10 tokens)\n```yaml\nport: 9090\ntoken: {canary_secret}\n```"
        )
        rt.on_pre_llm_call(session_id="s-zg", turn_id="t-at", user_message=at_msg, platform="telegram")
        assert (
            rt.on_transform_llm_output(
                response_text="8080",
                session_id="s-zg",
                turn_id="t-at",
                platform="telegram",
            )
            is None
        )
        rt.on_post_llm_call(
            session_id="s-zg",
            turn_id="t-at",
            user_message=at_msg,
            assistant_response="8080",
            platform="telegram",
        )
        rt.on_session_end(session_id="s-zg", turn_id="t-at", completed=True)

        # 2. Zero-tool authoritative `<memory-context>` (`memory_prefetch`) contradiction
        rt.on_pre_llm_call(
            session_id="s-zg",
            turn_id="t-mem",
            user_message="What port does our configuration bind?",
            platform="telegram",
        )
        assert (
            rt.on_transform_llm_output(
                response_text="Your configuration binds port 8080.",
                session_id="s-zg",
                turn_id="t-mem",
                platform="telegram",
                turn_grounding=[
                    {
                        "source": "memory_prefetch",
                        "ref": "memory_prefetch",
                        "status": "ok",
                        "turn_offset": 0,
                        "excerpt": f"Service configuration binds port 9090 ({canary_secret}).",
                    }
                ],
            )
            is None
        )
        rt.on_post_llm_call(
            session_id="s-zg",
            turn_id="t-mem",
            user_message="What port does our configuration bind?",
            assistant_response="Your configuration binds port 8080.",
            platform="telegram",
        )
        rt.on_session_end(session_id="s-zg", turn_id="t-mem", completed=True)

        # 3. Zero-tool gateway `quoted_reply` contradiction
        quote_msg = '[Replying to: "Service configuration binds port 9090."]\n\nRemind me which port?'
        rt.on_pre_llm_call(session_id="s-zg", turn_id="t-quote", user_message=quote_msg, platform="telegram")
        assert (
            rt.on_transform_llm_output(
                response_text="It binds port 8080.",
                session_id="s-zg",
                turn_id="t-quote",
                platform="telegram",
            )
            is None
        )
        rt.on_post_llm_call(
            session_id="s-zg",
            turn_id="t-quote",
            user_message=quote_msg,
            assistant_response="It binds port 8080.",
            platform="telegram",
        )
        rt.on_session_end(session_id="s-zg", turn_id="t-quote", completed=True)

        # 4. Zero-tool authoritative `prior_tool` (turn_offset=-1) contradiction
        rt.on_pre_llm_call(
            session_id="s-zg",
            turn_id="t-prior",
            user_message="Which port did config.yaml show earlier?",
            platform="telegram",
        )
        prior_grounding = [
            {
                "source": "prior_tool",
                "ref": f"read_file:config_{canary_secret}.yaml",
                "status": "ok",
                "turn_offset": -1,
                "excerpt": f"port: 9090 # {canary_secret}",
            }
        ]
        assert (
            rt.on_transform_llm_output(
                response_text="Earlier config.yaml showed port 8080.",
                session_id="s-zg",
                turn_id="t-prior",
                platform="telegram",
                turn_grounding=prior_grounding,
            )
            is None
        )
        rt.on_post_llm_call(
            session_id="s-zg",
            turn_id="t-prior",
            user_message="Which port did config.yaml show earlier?",
            assistant_response="Earlier config.yaml showed port 8080.",
            platform="telegram",
            turn_grounding=prior_grounding,
        )
        rt.on_session_end(session_id="s-zg", turn_id="t-prior", completed=True)

        rt.on_session_finalize(session_id="s-zg")

        # 5. Unrelated coding turn & post-tool chitchat with memory_prefetch + prior_tool -> 0 LLM calls!
        calls_before_skip = len(ctx.seen_llm_calls)
        rt.on_pre_llm_call(
            session_id="s-skip",
            turn_id="t-unrelated",
            user_message="How does binary search work?",
            platform="telegram",
        )
        unrelated_grounding = [
            {
                "source": "memory_prefetch",
                "ref": "memory_prefetch",
                "status": "ok",
                "turn_offset": 0,
                "excerpt": "Production PostgreSQL listens on port 9090.",
            },
            {
                "source": "prior_tool",
                "ref": "terminal:pytest",
                "status": "ok",
                "turn_offset": -1,
                "excerpt": "12 passed in 0.4s",
            },
        ]
        assert (
            rt.on_transform_llm_output(
                response_text="Binary search halves the interval in O(log n) steps: `mid = (lo + hi) // 2`.",
                session_id="s-skip",
                turn_id="t-unrelated",
                platform="telegram",
                turn_grounding=unrelated_grounding,
            )
            is None
        )
        rt.on_post_llm_call(
            session_id="s-skip",
            turn_id="t-unrelated",
            user_message="How does binary search work?",
            assistant_response="Binary search halves the interval in O(log n) steps: `mid = (lo + hi) // 2`.",
            platform="telegram",
            turn_grounding=unrelated_grounding,
        )
        rt.on_session_end(session_id="s-skip", turn_id="t-unrelated", completed=True)
        rt.on_session_finalize(session_id="s-skip")
        assert len(ctx.seen_llm_calls) == calls_before_skip
    finally:
        rt.close()

    assert [tid for tid, _ in persisted] == ["t-at", "t-mem", "t-quote", "t-prior"]
    assert all(txt == "The grounded configuration binds port 9090." for _, txt in persisted)
    assert [tid for tid, _ in edited] == ["t-at", "t-mem", "t-quote", "t-prior"]
    assert all(
        txt.startswith("The grounded configuration binds port 9090.\n\n♻️ corrected in ")
        for _, txt in edited
    )
    assert ctx.posted == []

    snap = TelemetryManager(data_dir).read_snapshot()
    assert verify_kpi_partition(snap["kpis"]) is True
    assert snap["kpis"]["patched"] == 4
    assert snap["kpis"]["skipped"] == 1


def test_capture_bound_session_key_ignores_ambient_env_and_conftest_scrubs_hermes_vars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``capture_bound_session_key`` must trust task-local ``bound_session_key()`` without env fallback."""
    import os

    from async_delivery import capture_bound_session_key

    # Autouse conftest fixture must scrub any ambient HERMES_SESSION_* / HERMES_* session vars.
    assert "HERMES_SESSION_KEY" not in os.environ
    assert "HERMES_SESSION_ID" not in os.environ
    assert "HERMES_SINGLE_QUERY_SESSION" not in os.environ

    # Even if an unrelated parent process exported HERMES_SESSION_KEY, capture_bound_session_key()
    # must NOT fall back to get_session_env() -> os.environ when bound_session_key() returns "".
    monkeypatch.setenv("HERMES_SESSION_KEY", "agent:main:telegram:dm:stale:999")
    fake_sc = types.ModuleType("gateway.session_context")
    fake_sc.bound_session_key = lambda: ""  # type: ignore[attr-defined]
    fake_sc.get_session_env = lambda name, default="": os.environ.get(name, default)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "gateway.session_context", fake_sc)
    assert capture_bound_session_key() == ""

    # When bound_session_key() IS bound for the active turn, return it faithfully.
    fake_sc.bound_session_key = lambda: "agent:main:telegram:dm:active:123"  # type: ignore[attr-defined]
    assert capture_bound_session_key() == "agent:main:telegram:dm:active:123"

    # Legacy fallback: when bound_session_key is absent, prefer task-local bound_session_env over os.environ.
    legacy_sc = types.ModuleType("gateway.session_context")
    legacy_sc.bound_session_env = lambda _name: ""  # type: ignore[attr-defined]
    legacy_sc.get_session_env = lambda name, default="": os.environ.get(name, default)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "gateway.session_context", legacy_sc)
    assert capture_bound_session_key() == ""

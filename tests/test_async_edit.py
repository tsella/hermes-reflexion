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

from async_delivery import choose_correction
from config import ReflexionConfig
from constants import (
    ASYNC_EDIT_HOST_ISOLATION_UNSUPPORTED,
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
    EVIDENCE_CONTRADICTION,
    LOGGER_NAME,
    OUTCOME_PATCHED,
    OUTCOME_REFLECTED_ONLY,
    PURPOSE_REFLECT_ONLY,
    PURPOSE_REFLECT_PATCH,
    PURPOSE_TIER2_VERIFY,
    UNSUPPORTED_FABRICATION,
)
from runtime import ReflexionRuntime, _TurnState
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
        deadline = time.monotonic() + 3.0
        while len(ctx.seen_llm_calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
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
    assert [c["purpose"] for c in base_ctx.seen_llm_calls] == [
        PURPOSE_TIER2_VERIFY,
        PURPOSE_REFLECT_ONLY,
        PURPOSE_TIER2_VERIFY,
        PURPOSE_REFLECT_ONLY,
    ]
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
    import threading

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
        wait_patch = time.monotonic() + 2.0
        while len(ctx.seen_llm_calls) < 4 and time.monotonic() < wait_patch:
            time.sleep(0.01)
        cb_slow = adapter.pop_post_delivery_callback(slow_key, generation=2)
        assert cb_slow is not None
        asyncio.run(cb_slow())

        events_after_slow = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=5)
        assert len(events_after_slow) == 2
        assert events_after_slow[-1]["outcome"] == OUTCOME_PATCHED
        assert ASYNC_FOLLOWUP_POST_DELIVERY in events_after_slow[-1]["codes"]
        assert len(sent_followups) == 1

        # 3. Cancelled _deliver task (asyncio.CancelledError) settles ticket immediately without hanging.
        cancel_key = "tg:cancelled"
        adapter._active_sessions[cancel_key] = types.SimpleNamespace(_hermes_run_generation=3)
        fake_sc.bound_session_key = lambda: cancel_key  # type: ignore[attr-defined]
        fake_sc._SESSION_TURN_EVENT.set(types.SimpleNamespace(_hermes_run_generation=3))  # type: ignore[attr-defined]

        block_llm = threading.Event()
        orig_llm_fn = ctx.llm.complete_structured

        def _gated_llm(**kw: Any) -> dict[str, Any]:
            block_llm.wait(timeout=2.0)
            return orig_llm_fn(**kw)

        ctx.llm = types.SimpleNamespace(complete_structured=_gated_llm)
        _drive_async_edit_turn(rt, turn_id="t-cancelled-deliver", platform="telegram")
        cb_cancel = adapter.pop_post_delivery_callback(cancel_key, generation=3)
        assert cb_cancel is not None

        async def _cancel_runner() -> None:
            task = asyncio.create_task(cb_cancel())
            await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(_cancel_runner())
        block_llm.set()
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


"""Tests for 8-state KPI algebra, cross-interface stream guards, timeouts, and multi-process locks."""

from __future__ import annotations

import json
import logging
import multiprocessing
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from config import (
    ReflexionConfig,
    is_gateway_streaming_active,
    resolve_hook_callback_timeout,
)
from constants import (
    EVIDENCE_CONTRADICTION,
    LOGGER_NAME,
    OMITTED_TOOL_FAILURE,
    OUTCOME_CLEAN,
    OUTCOME_PATCHED,
    OUTCOME_REFLECTED_ONLY,
    OUTCOME_REJECTED,
    OUTCOME_SKIPPED,
    PRE_VERIFY_RETRY_RESOLVED,
    SAFE_RECONCILE_EDIT_CHARS,
    SKIP_ABORTED_OR_EMPTY,
    SKIP_INTERNAL_FORK,
    SPLIT_EDIT_GUARD,
    STREAM_MODE_RELOAD_REQUIRED,
)
from reporter import handle_slash_command
from runtime import ReflexionRuntime
from storage import path_lock, read_jsonl_tail
from telemetry import TelemetryManager, TurnSettlement, verify_kpi_partition


def _mp_settlement_worker(data_dir_str: str, worker_id: int, count: int) -> None:
    """Top-level multiprocessing worker for cross-process path_lock & JSONL rotation stress test."""
    import storage as storage_mod
    import telemetry as tel_mod

    # Exercise JSONL rotation concurrently under tight byte threshold while accumulating KPI deltas
    orig_max = tel_mod.MAX_TELEMETRY_BYTES
    tel_mod.MAX_TELEMETRY_BYTES = 6144
    try:
        mgr = TelemetryManager(Path(data_dir_str))
        outcomes = (
            OUTCOME_CLEAN,
            OUTCOME_PATCHED,
            OUTCOME_REFLECTED_ONLY,
            OUTCOME_REJECTED,
            OUTCOME_SKIPPED,
        )
        for i in range(count):
            outcome = outcomes[(worker_id + i) % len(outcomes)]
            codes = (
                ("SKIP_NO_GROUNDING_SURFACE",)
                if outcome == OUTCOME_SKIPPED
                else (EVIDENCE_CONTRADICTION,)
            )
            mgr.commit_settlement(
                TurnSettlement(
                    outcome=outcome,
                    platform="telegram" if i % 2 == 0 else "cli",
                    reason_codes=codes,
                    tier1_ms=0.4,
                    verifier_ms=120.0 if outcome != OUTCOME_SKIPPED else 0.0,
                    iter_ms=(210.0,) if outcome == OUTCOME_PATCHED else (),
                    total_ms=330.4 if outcome == OUTCOME_PATCHED else 0.4,
                    evidence_items=1,
                    aux_tokens=50,
                    turn_ref=f"{worker_id:02x}{i:06x}",
                ),
                kpi_log_interval_turns=0,
            )
    finally:
        tel_mod.MAX_TELEMETRY_BYTES = orig_max
        del storage_mod


def test_all_eight_evaluated_outcomes_plus_skipped_and_zero_ipc_tool_hooks(tmp_path: Path) -> None:
    """Drive every terminal KPI outcome through ReflexionRuntime and verify closed partition math."""
    settings: dict[str, Any] = {
        "stream_mode": "reconcile",
        "max_reflexion_iterations": 1,
        "kpi_log_interval_turns": 0,
    }
    get_config_calls = {"count": 0}
    fork_state = {"origin": ""}
    llm_behavior = {"verifier": "clean", "reflector": "patch"}

    class _ConfigurableLlm:
        def complete_structured(self, *, purpose: str = "", **_kw: Any) -> Any:
            if purpose == "tier2_verify":
                mode = llm_behavior["verifier"]
                if mode == "clean":
                    return SimpleNamespace(
                        parsed={"flagged": False, "claims": []},
                        usage={"total_tokens": 40},
                    )
                if mode == "flag":
                    return SimpleNamespace(
                        parsed={
                            "flagged": True,
                            "issues": [{"code": EVIDENCE_CONTRADICTION, "confidence": 0.95}],
                        },
                        usage={"total_tokens": 60},
                    )
                if mode == "timeout":
                    raise TimeoutError("simulated verifier timeout")
                raise RuntimeError("simulated verifier provider failure")

            rmode = llm_behavior["reflector"]
            if rmode == "patch":
                return SimpleNamespace(
                    parsed={
                        "reflection_lesson": "Verify reported metrics against tool output before replying.",
                        "patched_response": "The service has 5 healthy replicas running.",
                    },
                    usage={"total_tokens": 80},
                )
            if rmode == "bad_patch":
                return SimpleNamespace(
                    parsed={
                        "reflection_lesson": "Keep grounded patches non-empty and complete.",
                        "patched_response": "x",  # triggers GATE_LENGTH_DRIFT -> OUTCOME_REJECTED
                    },
                    usage={"total_tokens": 50},
                )
            if rmode == "timeout":
                raise TimeoutError("simulated reflector timeout")
            raise ValueError("simulated reflector schema failure")

    def _get_config(key: str, default: Any = None) -> Any:
        get_config_calls["count"] += 1
        return settings.get(key, default)

    ctx = SimpleNamespace(
        state=SimpleNamespace(data_dir=str(tmp_path)),
        get_config=_get_config,
        redact_text=lambda s, force=False: s,
        fork_origin=lambda: fork_state["origin"],
        in_delegated_child=lambda: False,
        session_source=lambda: "cli",
        llm=_ConfigurableLlm(),
    )
    rt = ReflexionRuntime(ctx, registered_hold_stream=False)

    def _run_tool_turn(tid: str, draft: str = "The service has 9 healthy replicas running.") -> Any:
        rt.on_pre_llm_call(session_id="s-kpi", turn_id=tid, user_message="Check replicas", platform="cli")
        before_calls = get_config_calls["count"]
        rt.on_post_tool_call(
            tool_name="kubectl_status",
            args={"deploy": "api"},
            result='{"healthy_replicas": 5}',
            session_id="s-kpi",
            turn_id=tid,
            status="ok",
        )
        rt.on_post_api_request(
            session_id="s-kpi",
            turn_id=tid,
            usage={"prompt_tokens": 500, "output_tokens": 40},
            model="m1",
        )
        # ZERO ctx.get_config IPC calls during on_post_tool_call & on_post_api_request!
        assert get_config_calls["count"] == before_calls
        out = rt.on_transform_llm_output(
            response_text=draft,
            session_id="s-kpi",
            turn_id=tid,
            platform="cli",
        )
        rt.on_post_llm_call(
            session_id="s-kpi",
            turn_id=tid,
            assistant_response=out or draft,
            platform="cli",
        )
        rt.on_session_end(session_id="s-kpi", turn_id=tid, completed=True)
        return out

    # 1. SKIPPED (chitchat, fork, and aborted turn via on_session_end)
    rt.on_pre_llm_call(session_id="s-kpi", turn_id="t-skip-chat", user_message="Hi!", platform="cli")
    assert (
        rt.on_transform_llm_output(
            response_text="Hello there!", session_id="s-kpi", turn_id="t-skip-chat", platform="cli"
        )
        is None
    )
    rt.on_session_end(session_id="s-kpi", turn_id="t-skip-chat", completed=True)

    fork_state["origin"] = "btw"
    assert (
        rt.on_transform_llm_output(
            response_text="Side answer", session_id="s-kpi", turn_id="t-skip-fork", platform="cli"
        )
        is None
    )
    fork_state["origin"] = ""

    rt.on_pre_llm_call(session_id="s-kpi", turn_id="t-skip-abort", user_message="Run", platform="cli")
    rt.on_session_end(session_id="s-kpi", turn_id="t-skip-abort", interrupted=True)

    # 2. CLEAN
    llm_behavior.update(verifier="clean", reflector="patch")
    assert _run_tool_turn("t-clean", "The service has 5 healthy replicas running.") is None

    # 3. VERIFIER_TIMEOUT
    llm_behavior.update(verifier="timeout")
    assert _run_tool_turn("t-v-timeout") is None

    # 4. VERIFIER_ERROR (also resets consecutive timeout strikes so circuit breaker stays closed!)
    llm_behavior.update(verifier="error")
    assert _run_tool_turn("t-v-error") is None

    # 5. PATCHED
    llm_behavior.update(verifier="flag", reflector="patch")
    assert _run_tool_turn("t-patched") == "The service has 5 healthy replicas running."

    # 6. REJECTED
    llm_behavior.update(verifier="flag", reflector="bad_patch")
    assert _run_tool_turn("t-rejected") is None

    # 7. REFLECTOR_TIMEOUT
    llm_behavior.update(verifier="flag", reflector="timeout")
    assert _run_tool_turn("t-r-timeout") is None

    # 8. REFLECTOR_ERROR
    llm_behavior.update(verifier="flag", reflector="error")
    assert _run_tool_turn("t-r-error") is None

    # 9. REFLECTED_ONLY (observe_only mode) + reflection-only error check
    settings["stream_mode"] = "observe_only"
    rt._cfg_cache.invalidate()
    llm_behavior.update(verifier="flag", reflector="patch")
    assert _run_tool_turn("t-reflected-only") is None

    llm_behavior.update(verifier="flag", reflector="error")
    assert _run_tool_turn("t-reflect-only-err") is None

    snap = TelemetryManager(tmp_path).read_snapshot()
    kpis = snap["kpis"]
    assert verify_kpi_partition(kpis) is True
    assert kpis["skipped"] == 3
    assert kpis["clean"] == 1
    assert kpis["verifier_timeout"] == 1
    assert kpis["verifier_error"] == 1
    assert kpis["patched"] == 1
    assert kpis["reflected_only"] == 1
    assert kpis["rejected"] == 1
    assert kpis["reflector_timeout"] == 1
    assert kpis["reflector_error"] == 2
    assert kpis["evaluated"] == 9
    assert kpis["turns_seen"] == 12
    assert snap["skip_reasons"][SKIP_INTERNAL_FORK] == 1
    assert snap["skip_reasons"][SKIP_ABORTED_OR_EMPTY] == 1


def test_pre_verify_coding_retry_observe_only_and_async_audit_drain(tmp_path: Path) -> None:
    mode_holder = {"stream_mode": "reconcile"}
    redact_calls: list[bool] = []

    class _Llm:
        def complete_structured(self, *, purpose: str = "", **_kw: Any) -> Any:
            if purpose == "tier2_verify":
                return SimpleNamespace(
                    parsed={
                        "flagged": True,
                        "issues": [{"code": OMITTED_TOOL_FAILURE, "confidence": 0.92}],
                    },
                    usage={"total_tokens": 50},
                )
            time.sleep(0.08)
            return SimpleNamespace(
                parsed={
                    "reflection_lesson": "Always disclose unresolved deployment errors from terminal.",
                },
                usage={"total_tokens": 45},
            )

    class _CleanAfterRetryLlm:
        def complete_structured(self, *, purpose: str = "", **_kw: Any) -> Any:
            if purpose == "tier2_verify":
                return SimpleNamespace(parsed={"flagged": False, "claims": []}, usage={"total_tokens": 30})
            return _Llm().complete_structured(purpose=purpose)

    active_llm: list[Any] = [_CleanAfterRetryLlm()]

    ctx = SimpleNamespace(
        state=SimpleNamespace(data_dir=str(tmp_path)),
        get_config=lambda k, d=None: mode_holder["stream_mode"] if k == "stream_mode" else d,
        redact_text=lambda s, force=False: (redact_calls.append(force) or s),
        fork_origin=lambda: "",
        in_delegated_child=lambda: False,
        session_source=lambda: "cli",
        llm=SimpleNamespace(
            complete_structured=lambda **kw: active_llm[0].complete_structured(**kw)
        ),
    )
    rt = ReflexionRuntime(ctx, registered_hold_stream=False)

    # 1. pre_verify gates off empty session_id, non-coding (unheld), and attempt > 0
    rt.on_pre_llm_call(session_id="s-pv", turn_id="t-pv", user_message="Fix bug", platform="cli")
    rt.on_post_tool_call(
        tool_name="terminal",
        args={"command": "pytest -q"},
        result='{"exit_code": 1, "output": "1 failed"}',
        session_id="s-pv",
        turn_id="t-pv",
        status="error",
    )
    assert rt.on_pre_verify(session_id="", coding=True, attempt=0, final_response="Done") is None
    assert rt.on_pre_verify(session_id="s-pv", coding=False, attempt=0, final_response="Done") is None
    assert rt.on_pre_verify(session_id="s-pv", coding=True, attempt=1, final_response="Done") is None

    # Eligible coding=True, attempt=0 returns continue nudge!
    nudge = rt.on_pre_verify(session_id="s-pv", coding=True, attempt=0, final_response="All fixed!")
    assert nudge is not None and nudge["action"] == "continue"
    assert "pytest" not in nudge["message"] or "test_command" in nudge["message"]

    # Actor runs corrective pytest -> passes -> final transform settles as PATCHED (PRE_VERIFY_RETRY_RESOLVED)
    rt.on_post_tool_call(
        tool_name="terminal",
        args={"command": "pytest -q"},
        result='{"exit_code": 0, "output": "5 passed"}',
        session_id="s-pv",
        turn_id="t-pv",
        status="ok",
    )
    assert (
        rt.on_transform_llm_output(
            response_text="Fixed the bug and all 5 tests now pass.",
            session_id="s-pv",
            turn_id="t-pv",
            platform="cli",
        )
        is None
    )
    rt.on_session_end(session_id="s-pv", turn_id="t-pv", completed=True)

    snap_pv = TelemetryManager(tmp_path).read_snapshot()
    assert snap_pv["kpis"]["patched"] == 1
    assert snap_pv["by_reason_code"][PRE_VERIFY_RETRY_RESOLVED] == 1
    assert snap_pv["pre_verify_nudges_total"] == 1

    # 2. async_audit mode: pre_verify disabled, 0 foreground LLM wait, drains in on_session_finalize -> None
    mode_holder["stream_mode"] = "async_audit"
    active_llm[0] = _Llm()
    rt._cfg_cache.invalidate()
    redact_calls.clear()

    rt.on_pre_llm_call(session_id="s-async", turn_id="t-async", user_message="Deploy app", platform="cli")
    rt.on_post_tool_call(
        tool_name="terminal",
        args={"command": "./deploy.sh"},
        result='{"exit_code": 1, "stderr": "connection refused"}',
        session_id="s-async",
        turn_id="t-async",
        status="error",
    )
    assert rt.on_pre_verify(session_id="s-async", coding=True, attempt=0, final_response="Done") is None
    assert (
        rt.on_transform_llm_output(
            response_text="Deployed successfully!",
            session_id="s-async",
            turn_id="t-async",
            platform="cli",
        )
        is None
    )
    rt.on_post_llm_call(
        session_id="s-async",
        turn_id="t-async",
        assistant_response="Deployed successfully!",
        platform="cli",
    )
    # Parent bridge redact(force=True) ran synchronously during on_post_llm_call
    assert True in redact_calls

    finalize_ret = rt.on_session_finalize(session_id="s-async")
    assert finalize_ret is None

    snap_async = TelemetryManager(tmp_path).read_snapshot()
    assert verify_kpi_partition(snap_async["kpis"]) is True
    assert snap_async["kpis"]["reflected_only"] == 1
    mem_next = rt.on_pre_llm_call(
        session_id="s-async", turn_id="t-async-2", user_message="Next task", platform="cli"
    )
    assert mem_next is not None and "<reflexion-memory>" in mem_next["context"]
    rt.close()


def test_streaming_config_edit_caps_cli_append_note_and_reload_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # 1. Exact StreamingConfig detection across telegram, discord, slack, whatsapp
    for plat, expected_cap in (
        ("telegram", 3900),
        ("discord", 1850),
        ("slack", 3400),
        ("whatsapp", 3800),
    ):
        assert SAFE_RECONCILE_EDIT_CHARS[plat] == expected_cap
        # Default (no streaming config) -> False
        assert is_gateway_streaming_active(plat, raw_cfg={}, hermes_home=tmp_path) is False
        # Global streaming enabled -> True
        assert (
            is_gateway_streaming_active(
                plat, raw_cfg={"streaming": {"enabled": True}}, hermes_home=tmp_path
            )
            is True
        )
        # YAML 1.1 mode: off -> False -> disabled
        assert (
            is_gateway_streaming_active(
                plat, raw_cfg={"streaming": {"mode": False}}, hermes_home=tmp_path
            )
            is False
        )
        # Per-platform override display.platforms.<plat>.streaming: false overrides global enabled!
        assert (
            is_gateway_streaming_active(
                plat,
                raw_cfg={
                    "streaming": {"enabled": True},
                    "display": {"platforms": {plat: {"streaming": False}}},
                },
                hermes_home=tmp_path,
            )
            is False
        )

    # gateway.json fallback on disk
    gw_home = tmp_path / "gw_home"
    gw_home.mkdir()
    (gw_home / "gateway.json").write_text(
        json.dumps({"streaming": {"enabled": True}}), encoding="utf-8"
    )
    assert is_gateway_streaming_active("telegram", raw_cfg={}, hermes_home=gw_home) is True

    # 2. Runtime reconcile split-cap enforcement: streaming OFF patches 5000 chars; streaming ON guards >3900
    host_cfg_holder: dict[str, Any] = {"streaming": {"enabled": False}}
    import config as config_mod

    monkeypatch.setattr(config_mod, "_load_readonly_host_config", lambda: dict(host_cfg_holder))

    long_orig = "Metric summary line with 99 items.\n" * 130  # ~4550 chars (> 3900 Telegram cap)
    long_patch = "Metric summary line with 42 items.\n" * 130

    class _PatchLlm:
        def complete_structured(self, *, purpose: str = "", **_kw: Any) -> Any:
            if purpose == "tier2_verify":
                return SimpleNamespace(
                    parsed={
                        "flagged": True,
                        "issues": [{"code": EVIDENCE_CONTRADICTION, "confidence": 0.95}],
                    }
                )
            return SimpleNamespace(
                parsed={
                    "reflection_lesson": "Match item counts to tool JSON before sending long summaries.",
                    "patched_response": long_patch,
                }
            )

    plugin_settings: dict[str, Any] = {"stream_mode": "reconcile", "cli_stream_patch_style": "replace"}
    session_src = {"val": "cli"}
    data_dir = gw_home / "plugin-data" / "hermes-reflexion"
    ctx = SimpleNamespace(
        state=SimpleNamespace(data_dir=str(data_dir)),
        get_config=lambda k, d=None: plugin_settings.get(k, d),
        redact_text=lambda s, force=False: s,
        fork_origin=lambda: "",
        in_delegated_child=lambda: False,
        session_source=lambda: session_src["val"],
        llm=_PatchLlm(),
    )
    rt = ReflexionRuntime(ctx, registered_hold_stream=False)

    # Streaming OFF -> 4550-char Telegram reply IS patched!
    rt.on_pre_llm_call(session_id="s-tg", turn_id="t-tg-off", user_message="Report", platform="telegram")
    rt.on_post_tool_call(
        tool_name="metrics_tool", result='{"items": 42}', session_id="s-tg", turn_id="t-tg-off", status="ok"
    )
    out_off = rt.on_transform_llm_output(
        response_text=long_orig, session_id="s-tg", turn_id="t-tg-off", platform="telegram"
    )
    assert out_off == long_patch

    # Streaming ON -> 4550-char Telegram reply settles as REFLECTED_ONLY (SPLIT_EDIT_GUARD) & returns None!
    host_cfg_holder["streaming"] = {"enabled": True}
    rt._cfg_cache.invalidate()
    rt.on_pre_llm_call(session_id="s-tg", turn_id="t-tg-on", user_message="Report", platform="telegram")
    rt.on_post_tool_call(
        tool_name="metrics_tool", result='{"items": 42}', session_id="s-tg", turn_id="t-tg-on", status="ok"
    )
    out_on = rt.on_transform_llm_output(
        response_text=long_orig, session_id="s-tg", turn_id="t-tg-on", platform="telegram"
    )
    assert out_on is None
    snap_tg = TelemetryManager(data_dir).read_snapshot()
    assert snap_tg["by_reason_code"][SPLIT_EDIT_GUARD] == 1
    assert snap_tg["kpis"]["reflected_only"] == 1

    # Reload drift warning when live stream_mode changes to "hold" without plugin reload (P2-2)
    caplog.set_level(logging.WARNING, logger=LOGGER_NAME)
    plugin_settings["stream_mode"] = "hold"
    rt._cfg_cache.invalidate()
    rt.on_pre_llm_call(session_id="s-tg", turn_id="t-drift", user_message="Hi", platform="telegram")
    assert any(STREAM_MODE_RELOAD_REQUIRED in rec.getMessage() for rec in caplog.records)

    # 3. CLI append_note vs replace + oneshot & HERMES_SINGLE_QUERY_SESSION guards
    plugin_settings["stream_mode"] = "reconcile"
    plugin_settings["cli_stream_patch_style"] = "append_note"
    rt._cfg_cache.invalidate()

    class _ShortNoteLlm:
        def complete_structured(self, *, purpose: str = "", **_kw: Any) -> Any:
            if purpose == "tier2_verify":
                return SimpleNamespace(
                    parsed={
                        "flagged": True,
                        "issues": [{"code": EVIDENCE_CONTRADICTION, "confidence": 0.95}],
                    }
                )
            return SimpleNamespace(
                parsed={
                    "reflection_lesson": "Verify port numbers against config file reads.",
                    "patched_response": "The config actually binds port 8080, not 3000.",
                }
            )

    ctx.llm = _ShortNoteLlm()
    monkeypatch.delenv("HERMES_SINGLE_QUERY_SESSION", raising=False)

    # Interactive CLI REPL -> appends [Grounding note] even on short 24-char original reply!
    rt.on_pre_llm_call(session_id="s-cli", turn_id="t-cli-repl", user_message="Port?", platform="cli")
    rt.on_post_tool_call(
        tool_name="read_file", result='{"port": 8080}', session_id="s-cli", turn_id="t-cli-repl", status="ok"
    )
    out_note = rt.on_transform_llm_output(
        response_text="Server runs on port 3000.",
        session_id="s-cli",
        turn_id="t-cli-repl",
        platform="cli",
    )
    assert out_note is not None
    assert out_note.startswith("Server runs on port 3000.\n\n[Grounding note]:")

    # Oneshot session -> append_note guarded OFF -> full clean replacement!
    session_src["val"] = "oneshot"
    rt.on_pre_llm_call(session_id="s-cli", turn_id="t-cli-1shot", user_message="Port?", platform="cli")
    rt.on_post_tool_call(
        tool_name="read_file", result='{"port": 8080}', session_id="s-cli", turn_id="t-cli-1shot", status="ok"
    )
    out_oneshot = rt.on_transform_llm_output(
        response_text="Server runs on port 3000.",
        session_id="s-cli",
        turn_id="t-cli-1shot",
        platform="cli",
    )
    assert out_oneshot == "The config actually binds port 8080, not 3000."


def test_hung_llm_wall_clock_waiter_circuit_breaker_and_hook_timeout_zero(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # hook_callback_timeout: 0 (disabled) must NOT clamp total_budget_ms to 0 or 1000!
    assert resolve_hook_callback_timeout({"plugins": {"hook_callback_timeout": 0}}) == 0.0
    assert resolve_hook_callback_timeout({"plugins": {"hook_callback_timeout": -5}}) == -5.0
    cfg = ReflexionConfig(total_budget_ms=8000, verifier_timeout_ms=500)
    assert cfg.effective_budget_ms(0.0) == 8000
    assert cfg.effective_budget_ms(-1.0) == 8000
    assert cfg.effective_budget_ms(6.0) == 3000  # 0.5 * 6s = 3000ms

    llm_calls = {"count": 0}

    class _HungSleeperLlm:
        def complete_structured(self, **_kw: Any) -> Any:
            llm_calls["count"] += 1
            time.sleep(5.0)
            return SimpleNamespace(parsed={"flagged": False})

    ctx = SimpleNamespace(
        state=SimpleNamespace(data_dir=str(tmp_path)),
        get_config=lambda k, d=None: 500 if k == "verifier_timeout_ms" else d,
        redact_text=lambda s, force=False: s,
        fork_origin=lambda: "",
        in_delegated_child=lambda: False,
        session_source=lambda: "cli",
        llm=_HungSleeperLlm(),
    )
    rt = ReflexionRuntime(ctx, registered_hold_stream=True)
    caplog.set_level(logging.WARNING, logger=LOGGER_NAME)

    # 3 consecutive hung calls must each abort in < 0.8s (over a 5s sleeper!) and trip circuit breaker
    for idx in range(3):
        tid = f"t-hung-{idx}"
        rt.on_pre_llm_call(session_id="s-hung", turn_id=tid, user_message="Check", platform="cli")
        rt.on_post_tool_call(
            tool_name="read_file", result='{"ok": true}', session_id="s-hung", turn_id=tid, status="ok"
        )
        t_start = time.perf_counter()
        res = rt.on_transform_llm_output(
            response_text="All good.", session_id="s-hung", turn_id=tid, platform="cli"
        )
        elapsed_s = time.perf_counter() - t_start
        assert res is None  # Fails open even under hold_stream=True!
        assert elapsed_s < 0.8, f"Expected bounded waiter < 0.8s, took {elapsed_s:.3f}s"

    assert llm_calls["count"] == 3
    assert any("LLM_TIMEOUT_CIRCUIT_OPEN" in rec.getMessage() for rec in caplog.records)

    # 4th turn runs with circuit breaker OPEN -> 0 new LLM calls, completes in < 0.05s!
    rt.on_pre_llm_call(session_id="s-hung", turn_id="t-open", user_message="Check", platform="cli")
    rt.on_post_tool_call(
        tool_name="read_file", result='{"ok": true}', session_id="s-hung", turn_id="t-open", status="ok"
    )
    t_open = time.perf_counter()
    assert (
        rt.on_transform_llm_output(
            response_text="All good.", session_id="s-hung", turn_id="t-open", platform="cli"
        )
        is None
    )
    assert (time.perf_counter() - t_open) < 0.05
    assert llm_calls["count"] == 3  # Zero additional threads spawned while circuit open!

    snap = TelemetryManager(tmp_path).read_snapshot()
    assert verify_kpi_partition(snap["kpis"]) is True
    assert snap["kpis"]["verifier_timeout"] == 3
    assert snap["kpis"]["clean"] == 1


def test_non_nested_path_lock_multiprocess_stress_and_slash_export_sandbox(tmp_path: Path) -> None:
    # 1. Nested path_lock on the same thread is strictly forbidden (P2-B)
    file_a = tmp_path / "a.json"
    file_b = tmp_path / "b.json"
    with (
        path_lock(file_a),
        pytest.raises(RuntimeError, match="Nested path_lock acquisition is forbidden"),
        path_lock(file_b),
    ):
        pass

    # 2. 4-process concurrent kpi_snapshot.json delta RMW + JSONL rotation stress test
    mp_dir = tmp_path / "mp_store"
    mp_dir.mkdir()
    mp_ctx = multiprocessing.get_context("spawn")
    procs = [
        mp_ctx.Process(target=_mp_settlement_worker, args=(str(mp_dir), wid, 15))
        for wid in range(4)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=30.0)
        assert p.exitcode == 0

    mgr = TelemetryManager(mp_dir)
    snap = mgr.read_snapshot()
    assert verify_kpi_partition(snap["kpis"]) is True
    assert snap["kpis"]["turns_seen"] == 60
    assert (mp_dir / "telemetry.jsonl").is_file()
    assert (mp_dir / "telemetry.jsonl.1").is_file()
    tail_rows = read_jsonl_tail(mp_dir / "telemetry.jsonl", limit=100, include_rotated=True)
    assert 20 <= len(tail_rows) < 60
    if os.name != "nt":
        assert ((mp_dir / "kpi_snapshot.json").stat().st_mode & 0o777) == 0o600
        assert ((mp_dir / "telemetry.jsonl").stat().st_mode & 0o777) == 0o600

    # 3. /hermes-reflexion-stats slash export sandbox & window clamping
    assert "only permitted in local CLI" in handle_slash_command(
        f"summary --data-dir {tmp_path}", default_data_dir=mp_dir
    )

    outside_target = tmp_path / "escaped.md"
    assert "Export rejected" in handle_slash_command(
        "report --export ../escaped.md", default_data_dir=mp_dir
    )
    assert "Export rejected" in handle_slash_command(
        f"report --export {outside_target}", default_data_dir=mp_dir
    )
    assert not outside_target.exists()

    for reserved in ("kpi_snapshot.json", "TELEMETRY.JSONL", "episodic_memory.json", "foo.lock"):
        assert "Export rejected" in handle_slash_command(
            f"report --export {reserved}", default_data_dir=mp_dir
        )

    exports_dir = mp_dir / "exports"
    exports_dir.mkdir(exist_ok=True)
    sym_path = exports_dir / "symlink_escape.md"
    sym_path.symlink_to(outside_target)
    assert "Export rejected" in handle_slash_command(
        "report --export symlink_escape.md", default_data_dir=mp_dir
    )
    assert not outside_target.exists()

    ok_out = handle_slash_command(
        "report --window 999999 --export audit-report.md",
        default_data_dir=mp_dir,
        default_ttl_hours=48,
    )
    saved_report = exports_dir / "audit-report.md"
    assert saved_report.is_file()
    assert "Report exported to exports/audit-report.md" in ok_out
    assert "`W = 500`" in saved_report.read_text(encoding="utf-8")

    json_summary = json.loads(
        handle_slash_command("summary --window 999999 --format json", default_data_dir=mp_dir)
    )
    assert json_summary["window"] == 500
    assert json_summary["partition_valid"] is True


def test_mid_turn_transform_without_pre_llm_call_settles_strictly_once(tmp_path: Path) -> None:
    """If pre_llm_call did not register _TurnState (e.g. hot-enable mid-turn), transform_llm_output ->
    post_llm_call -> on_session_end must still commit KPI settlement strictly once per turn."""
    settings: dict[str, Any] = {
        "stream_mode": "reconcile",
        "enable_llm_verifier": False,
        "verify_toolless_turns": False,
        "kpi_log_interval_turns": 0,
    }
    ctx = SimpleNamespace(
        state=SimpleNamespace(data_dir=str(tmp_path)),
        get_config=lambda k, d=None: settings.get(k, d),
        redact_text=lambda s, force=False: s,
        fork_origin=lambda: "",
        in_delegated_child=lambda: False,
        session_source=lambda: "cli",
        llm=None,
    )
    rt = ReflexionRuntime(ctx, registered_hold_stream=False)

    # Turn 1 (skipped via Tier-0) without prior on_pre_llm_call
    assert (
        rt.on_transform_llm_output(
            response_text="Plain reply after mid-turn reload.",
            session_id="s-mid",
            turn_id="t-mid-1",
            platform="cli",
        )
        is None
    )
    rt.on_post_llm_call(
        session_id="s-mid",
        turn_id="t-mid-1",
        assistant_response="Plain reply after mid-turn reload.",
        platform="cli",
    )
    rt.on_session_end(session_id="s-mid", turn_id="t-mid-1", completed=True)

    # Turn 2 (evaluated clean via verify_toolless_turns=True) without prior on_pre_llm_call
    settings["verify_toolless_turns"] = True
    rt._cfg_cache.invalidate()
    assert (
        rt.on_transform_llm_output(
            response_text="Grounded structural reply.",
            session_id="s-mid",
            turn_id="t-mid-2",
            platform="cli",
        )
        is None
    )
    rt.on_post_llm_call(
        session_id="s-mid",
        turn_id="t-mid-2",
        assistant_response="Grounded structural reply.",
        platform="cli",
    )
    rt.on_session_end(session_id="s-mid", turn_id="t-mid-2", completed=True)

    snap = TelemetryManager(tmp_path).read_snapshot()
    kpis = snap["kpis"]
    assert verify_kpi_partition(kpis) is True
    assert kpis["turns_seen"] == 2
    assert kpis["skipped"] == 1
    assert kpis["evaluated"] == 1
    assert kpis["clean"] == 1


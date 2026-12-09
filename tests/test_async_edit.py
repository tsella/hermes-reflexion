"""Unit tests for the plugin-only ``async_edit`` correction follow-up (no core patch)."""

from __future__ import annotations

import time
import types
from pathlib import Path

import pytest

from config import ReflexionConfig
from constants import EVIDENCE_CONTRADICTION, UNSUPPORTED_FABRICATION, CORRECTION_MARKER
from runtime import ReflexionRuntime, _TurnState


class _FakeCtx:
    def __init__(self) -> None:
        self.posted: list[str] = []

    def post_message(self, text: str) -> dict:
        self.posted.append(text)
        return {"ok": True, "message_id": "m1"}


def _make_turn_state(platform: str = "telegram", cfg: ReflexionConfig | None = None,
                     created_mono: float | None = None) -> _TurnState:
    cfg = cfg or ReflexionConfig(stream_mode="async_edit", correction_show_latency=True,
                                 correction_followup_delay_ms=0)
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
        constraints=None,  # not used by _maybe_post_correction
        cached_cfg=types.SimpleNamespace(cfg=cfg),
    )
    if created_mono is not None:
        ts.created_mono = created_mono
    return ts


class _Self:
    def __init__(self, ctx: _FakeCtx) -> None:
        self.ctx = ctx

    def _correction_text(self, ts, text, **kwargs):  # bind the real gate/formatter
        return ReflexionRuntime._correction_text(self, ts, text, **kwargs)

    _minimal_correction = staticmethod(ReflexionRuntime._minimal_correction)

    def _choose_correction(self, ts, patched):
        return ReflexionRuntime._choose_correction(self, ts, patched)


def _run(ts: _TurnState, ctx: _FakeCtx, corrected: str = "the value is 42") -> list[str]:
    ReflexionRuntime._maybe_post_correction(_Self(ctx), ts, corrected)
    return ctx.posted


def test_hard_contradiction_posts_decorated_followup():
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
    assert "in " in text and "ms" in text  # latency shown when correction_show_latency=True


def test_soft_fabrication_does_not_post():
    ctx = _FakeCtx()
    ts = _make_turn_state()
    ts.last_reason_codes = (UNSUPPORTED_FABRICATION,)
    assert _run(ts, ctx) == []


def test_no_codes_does_not_post():
    ctx = _FakeCtx()
    ts = _make_turn_state()
    ts.last_reason_codes = ()
    assert _run(ts, ctx) == []


def test_non_deliverable_platform_does_not_post():
    ctx = _FakeCtx()
    ts = _make_turn_state(platform="cron")
    ts.last_reason_codes = (EVIDENCE_CONTRADICTION,)
    assert _run(ts, ctx) == []


def test_stale_correction_skipped_by_max_age():
    ctx = _FakeCtx()
    cfg = ReflexionConfig(stream_mode="async_edit", async_edit_max_age_ms=1000, correction_followup_delay_ms=0)
    ts = _make_turn_state(cfg=cfg, created_mono=time.monotonic() - 5.0)  # 5s old > 1s cap
    ts.last_reason_codes = (EVIDENCE_CONTRADICTION,)
    assert _run(ts, ctx) == []


def test_latency_hidden_when_flag_off():
    ctx = _FakeCtx()
    cfg = ReflexionConfig(stream_mode="async_edit", correction_show_latency=False, correction_followup_delay_ms=0)
    ts = _make_turn_state(cfg=cfg)
    ts.last_reason_codes = (EVIDENCE_CONTRADICTION,)
    posted = _run(ts, ctx)
    assert len(posted) == 1
    assert "in " not in posted[0] and "ms" not in posted[0]
    assert CORRECTION_MARKER in posted[0]


def test_custom_template_body_substitution():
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


def test_missing_post_message_is_safe():
    ts = _make_turn_state()
    ts.last_reason_codes = (EVIDENCE_CONTRADICTION,)
    # ctx without post_message -> no raise, no crash
    ReflexionRuntime._maybe_post_correction(_Self(object()), ts, "x")


def test_async_edit_mode_accepted_and_defaults():
    c = ReflexionConfig(stream_mode="async_edit")
    assert c.stream_mode == "async_edit"
    assert c.correction_show_latency is True
    assert "{body}" in c.correction_followup_template


def test_elapsed_override_used_for_marker():
    # The post-delivery path passes the reply->correction gap; the marker must show it,
    # not the (much larger) time since turn start.
    ts = _make_turn_state()
    ts.last_reason_codes = (EVIDENCE_CONTRADICTION,)
    text = ReflexionRuntime._correction_text(object(), ts, "x", elapsed_ms=250)
    assert text is not None and "in 250ms" in text


def test_minimal_correction_extracts_only_changed_sentence():
    orig = "Here are the results. 7 times 6 equals 43. Everything else looks fine."
    patched = "Here are the results. 7 times 6 equals 42. Everything else looks fine."
    out = ReflexionRuntime._minimal_correction(orig, patched)
    assert "42" in out
    assert "43" not in out
    assert "Everything else looks fine" not in out  # unchanged sentences dropped


def test_minimal_correction_falls_back_on_full_rewrite():
    orig = "Alpha beta gamma delta."
    patched = "Completely different content that shares nothing with the original text at all."
    assert ReflexionRuntime._minimal_correction(orig, patched) == patched


def test_minimal_correction_no_change_returns_patched():
    assert ReflexionRuntime._minimal_correction("same", "same") == "same"


def test_choose_correction_prefers_note():
    ts = _make_turn_state()
    ts.last_correction_note = "6 times 7 equals 42."
    out = ReflexionRuntime._choose_correction(_Self(_FakeCtx()), ts, "a long fully rewritten answer here")
    assert out == "6 times 7 equals 42."


def test_choose_correction_caps_overlong_note():
    ts = _make_turn_state()
    ts.last_correction_note = "word " * 200  # > 400 chars
    out = ReflexionRuntime._choose_correction(_Self(_FakeCtx()), ts, "patched")
    assert len(out) <= 401
    assert out.endswith("…")

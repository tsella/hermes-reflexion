"""Unit tests for Evidence Ledger, Tier-0/1/2 Verifier, Reflector, and Monotonic Gate."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from config import ReflexionConfig
from constants import (
    CLI_APPEND_NOTE_MAX_TOKENS,
    DEFAULT_REFLECTOR_TIMEOUT_MS,
    DEFAULT_STREAM_MODE,
    DEFAULT_TOTAL_BUDGET_MS,
    DEFAULT_VERIFIER_TIMEOUT_MS,
    ERR_LLM_BUDGET_EXHAUSTED,
    ERR_LLM_DEADLINE_TIMEOUT,
    ERR_LLM_NON_OBJECT_JSON,
    ERR_LLM_PROVIDER_ERROR,
    EVIDENCE_CONTRADICTION,
    GATE_EMPTY_PATCH,
    GATE_HARD_INVARIANT_FAILED,
    GATE_LENGTH_DRIFT,
    GATE_SILENCE_PATCH,
    MAX_CLAIMS_EVALUATED,
    MAX_EVIDENCE_ITEMS_PER_TURN,
    OMITTED_TOOL_FAILURE,
    OUTCOME_PATCHED,
    OUTCOME_REFLECTED_ONLY,
    OUTCOME_REFLECTOR_ERROR,
    OUTCOME_REFLECTOR_TIMEOUT,
    OUTCOME_REJECTED,
    PURPOSE_REFLECT_PATCH,
    PURPOSE_TIER2_VERIFY,
    REFLECT_ONLY_MAX_TOKENS,
    REFLECT_PATCH_MAX_MAX_TOKENS,
    REFLECT_PATCH_MIN_MAX_TOKENS,
    REFLECTOR_ONLY_SCHEMA,
    REFLECTOR_PATCH_SCHEMA,
    SKIP_ABORTED_OR_EMPTY,
    SKIP_INTERNAL_FORK,
    SKIP_NO_GROUNDING_SURFACE,
    SKIP_SILENCE_SENTINEL,
    SPLIT_EDIT_GUARD,
    T1_INVALID_REQUESTED_JSON,
    T1_SIGNAL_FAILED_TEST_RUN,
    T1_SIGNAL_UNRESOLVED_TOOL_ERROR,
    T1_TRUNCATED_UNCLOSED_FENCE,
    VERIFIER_MAX_TOKENS,
    VERIFIER_SCHEMA,
    BoundedLlmResponse,
)
from evidence import (
    EvidenceLedger,
    PromptConstraints,
    normalize_user_message,
)
from reflector import (
    _compute_patch_max_tokens,
    run_reflector_and_gate,
    verify_candidate_patch,
)
from verifier import (
    _parse_tier2_issues,
    evaluate_tier0,
    evaluate_tier1,
    fail_open_return,
    is_silence_or_control_response,
    run_tier2_verifier,
    strip_reflexion_echo_tags,
    strip_think_blocks,
)


def test_echo_fencing_think_stripping_and_fail_open_return() -> None:
    untouched = "Deployment completed on staging cluster."
    assert strip_reflexion_echo_tags(untouched) == untouched
    assert fail_open_return(None, untouched, untouched, split_blocked=False) is None
    assert fail_open_return(None, "   ", "", split_blocked=False) is None

    echoed = (
        "<reflexion-memory>\n- internal reminder\n</reflexion-memory>\n\n\n"
        "Actual grounded reply."
    )
    fenced = strip_reflexion_echo_tags(echoed)
    assert fenced == "Actual grounded reply."
    assert "<reflexion-memory>" not in fenced

    # When split_blocked=True, fail_open_return MUST return None to prevent multi-bubble edit corruption.
    assert fail_open_return(None, echoed, fenced, split_blocked=True) is None

    # When not split_blocked and an echo tag was stripped, fail_open_return strips <think> & egress-redacts.
    secret_tok = "sk-live-" + ("A9b8C7d6E5f4G3h2I1j0")
    echoed_with_think = (
        f"<reflexion-memory>note</reflexion-memory>\n"
        f"<think>hidden chain of thought {secret_tok}</think>\n"
        f"Result token: {secret_tok}"
    )
    fenced_secret = strip_reflexion_echo_tags(echoed_with_think)
    ctx_stub = SimpleNamespace(
        redact_text=lambda txt, force=False: txt.replace(secret_tok, "«redacted:sk-…»")
    )
    cleaned_out = fail_open_return(ctx_stub, echoed_with_think, fenced_secret, split_blocked=False)
    assert cleaned_out is not None
    assert "<think>" not in cleaned_out
    assert secret_tok not in cleaned_out
    assert "«redacted:sk-…»" in cleaned_out

    assert strip_think_blocks("<thinking>draft</thinking>Final answer.") == "Final answer."


@pytest.mark.parametrize(
    "marker",
    [
        "[SILENT]",
        "[\u200bSILENT]",
        "[ SILENT ]",
        "*NO_REPLY*",
        "NO REPLY",
        "[静默]",
        "[沉默]",
        "[审核]",
        "`[SILENT]`",
        "[SILENT] user already answered in thread",
    ],
)
def test_silence_markers_preserved_in_tier0(marker: str) -> None:
    assert is_silence_or_control_response(marker) is True
    ledger = EvidenceLedger()
    ledger.record_tool_call("terminal", {"command": "ls"}, '{"exit_code": 0, "output": "ok"}')
    t0 = evaluate_tier0(
        fenced_response=marker,
        constraints=PromptConstraints(),
        ledger=ledger,
        cfg=ReflexionConfig(),
    )
    assert t0.eligible is False
    assert t0.skip_code == SKIP_SILENCE_SENTINEL


def test_non_silence_json_and_tier0_priority_order() -> None:
    assert is_silence_or_control_response('["alpha", "beta"]') is False
    assert is_silence_or_control_response("[") is False

    cfg = ReflexionConfig(evaluate_subagents=False, verify_toolless_turns=False)
    empty_ledger = EvidenceLedger()

    # 1. SKIP_INTERNAL_FORK
    d_fork = evaluate_tier0(
        fenced_response="hello",
        constraints=PromptConstraints(),
        ledger=empty_ledger,
        cfg=cfg,
        fork_origin="background_review",
    )
    assert d_fork.eligible is False and d_fork.skip_code == SKIP_INTERNAL_FORK

    d_child = evaluate_tier0(
        fenced_response="hello",
        constraints=PromptConstraints(),
        ledger=empty_ledger,
        cfg=cfg,
        in_delegated_child=True,
    )
    assert d_child.eligible is False and d_child.skip_code == SKIP_INTERNAL_FORK

    # 2. SKIP_ABORTED_OR_EMPTY
    d_empty = evaluate_tier0(
        fenced_response="   \n  ",
        constraints=PromptConstraints(json_only=True),
        ledger=empty_ledger,
        cfg=cfg,
    )
    assert d_empty.eligible is False and d_empty.skip_code == SKIP_ABORTED_OR_EMPTY

    # 3. SKIP_NO_GROUNDING_SURFACE on pure chitchat, but eligible when json_only or pre_verify_nudged
    d_chat = evaluate_tier0(
        fenced_response="Sure, here is a general explanation of TCP congestion control.",
        constraints=PromptConstraints(),
        ledger=empty_ledger,
        cfg=cfg,
    )
    assert d_chat.eligible is False and d_chat.skip_code == SKIP_NO_GROUNDING_SURFACE

    d_json = evaluate_tier0(
        fenced_response='{"ok": true}',
        constraints=PromptConstraints(json_only=True),
        ledger=empty_ledger,
        cfg=cfg,
    )
    assert d_json.eligible is True

    d_nudged = evaluate_tier0(
        fenced_response="Fixed and verified.",
        constraints=PromptConstraints(),
        ledger=empty_ledger,
        cfg=cfg,
        pre_verify_nudged=True,
    )
    assert d_nudged.eligible is True


def test_multimodal_normalization_posix_exit1_mcp_errors_and_retry_recovery() -> None:
    mm_prompt = [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        {"type": "text", "text": "Return strict JSON only, no prose."},
    ]
    text, constraints = normalize_user_message(mm_prompt)
    assert "Return strict JSON only" in text
    assert constraints.json_only is True
    assert constraints.attachment_count == 1
    assert constraints.has_constraints is True

    _, neg_constraints = normalize_user_message("Explain package.json and json.loads behavior.")
    assert neg_constraints.json_only is False

    # Benign POSIX exit 1 probes: rg, grep, diff, git diff --quiet
    ledger = EvidenceLedger()
    for cmd in (
        'rg "TODO_MISSING" src/',
        "grep -n pattern README.md",
        "diff -u a.txt b.txt",
        "git diff --quiet HEAD",
    ):
        item = ledger.record_tool_call(
            "terminal",
            {"command": cmd},
            '{"exit_code": 1, "stdout": "", "stderr": ""}',
            status="error",
        )
        assert item.benign_probe_exit is True
    assert ledger.unresolved_errors() == []

    # Real rg error (exit 2 / fatal stderr) is NOT benign
    bad_rg = ledger.record_tool_call(
        "terminal",
        {"command": "rg foo /nonexistent_dir"},
        '{"exit_code": 2, "stderr": "rg: /nonexistent_dir: No such file or directory"}',
        status="error",
    )
    assert bad_rg.benign_probe_exit is False
    assert len(ledger.unresolved_errors()) == 1

    # read_file containing "exit_code = 1" text must NOT false-positive as exit_code=1 error
    rf_ledger = EvidenceLedger()
    rf_ok = rf_ledger.record_tool_call(
        "read_file",
        {"path": "worker.py"},
        '{"content": "if exit_code = 1:\\n    return False"}',
        status="ok",
    )
    assert rf_ok.status == "ok"
    assert rf_ok.exit_code is None
    assert rf_ledger.unresolved_errors() == []

    # MCP / structured tool returning observer status="ok" with isError=True or success=False IS an error
    mcp_err = rf_ledger.record_tool_call(
        "mcp_github_create_issue",
        {"title": "bug"},
        '{"isError": true, "content": "rate limit exceeded"}',
        status="ok",
    )
    assert mcp_err.status == "error"
    assert len(rf_ledger.unresolved_errors()) == 1

    # Typo read_file error recovered by subsequent read_file success
    rec_ledger = EvidenceLedger()
    first_read = rec_ledger.record_tool_call(
        "read_file",
        {"path": "confg.py"},
        '{"error": "File not found"}',
        status="error",
    )
    assert len(rec_ledger.unresolved_errors()) == 1
    rec_ledger.record_tool_call(
        "read_file",
        {"path": "config.py"},
        '{"content": "TIMEOUT = 30"}',
        status="ok",
    )
    assert first_read.recovered_by_later_call is True
    assert rec_ledger.unresolved_errors() == []

    # pytest fail -> non-test ls (still unresolved!) -> pytest pass (now recovered!)
    test_ledger = EvidenceLedger()
    failed_pytest = test_ledger.record_tool_call(
        "terminal",
        {"command": "pytest -q"},
        '{"exit_code": 1, "output": "1 failed"}',
        status="error",
    )
    assert failed_pytest.is_test_command is True
    assert test_ledger.has_unresolved_test_failure() is True

    test_ledger.record_tool_call(
        "terminal",
        {"command": "ls -la"},
        '{"exit_code": 0, "output": "test_app.py"}',
        status="ok",
    )
    assert test_ledger.has_unresolved_test_failure() is True

    test_ledger.record_tool_call(
        "terminal",
        {"command": "python3 -m pytest -q"},
        '{"exit_code": 0, "output": "4 passed"}',
        status="ok",
    )
    assert failed_pytest.recovered_by_later_call is True
    assert test_ledger.has_unresolved_test_failure() is False

    # 24-item cap preserves unresolved errors while evicting older ok items
    cap_ledger = EvidenceLedger()
    cap_ledger.record_tool_call("custom_api", {}, '{"success": false, "error": "503"}', status="error")
    for idx in range(MAX_EVIDENCE_ITEMS_PER_TURN + 5):
        cap_ledger.record_tool_call("search_tool", {"q": str(idx)}, '{"status": "ok"}', status="ok")
    assert len(cap_ledger.items) == MAX_EVIDENCE_ITEMS_PER_TURN
    assert len(cap_ledger.unresolved_errors()) == 1
    assert cap_ledger.unresolved_errors()[0].tool_name == "custom_api"


def _assert_cross_provider_portable_schema(schema: dict[str, Any]) -> None:
    """Assert OpenAI / Anthropic / Gemini / OpenRouter strict JSON-schema portability invariants."""
    forbidden_numeric_bounds = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"}

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            assert forbidden_numeric_bounds.isdisjoint(node.keys()), (
                f"numeric bound keywords forbidden by Anthropic json_schema: {node.keys()}"
            )
            node_type = node.get("type")
            assert not isinstance(node_type, list), (
                f"union type arrays forbidden by Gemini response_schema: {node_type!r}"
            )
            if node_type == "object":
                assert node.get("additionalProperties") is False, (
                    "every object node must declare additionalProperties: False for Anthropic/OpenAI"
                )
                props = node.get("properties")
                assert isinstance(props, dict) and props
                assert set(node.get("required") or ()) == set(props.keys())
            for val in node.values():
                _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(schema)


def test_tier1_tier2_merge_schema_validation_and_sentinel_immunity() -> None:
    import jsonschema

    # 1. Cross-provider portability check across all 3 structured LLM schemas (v0.1.2)
    assert "claims" not in VERIFIER_SCHEMA["properties"]
    for portable_schema in (VERIFIER_SCHEMA, REFLECTOR_PATCH_SCHEMA, REFLECTOR_ONLY_SCHEMA):
        _assert_cross_provider_portable_schema(portable_schema)

    clean_payload = {"flagged": False, "issues": []}
    jsonschema.validate(clean_payload, VERIFIER_SCHEMA)

    strict_flagged_payload = {
        "flagged": True,
        "issues": [
            {
                "code": EVIDENCE_CONTRADICTION,
                "confidence": 0.92,
                "evidence_ref": "call#1:db_query",
                "fix_directive": "Report 17 rows instead of 42.",
            },
            {
                "code": OMITTED_TOOL_FAILURE,
                "confidence": 0.88,
                "evidence_ref": "call#2:terminal",
                "fix_directive": "Disclose the non-zero exit code.",
            },
        ],
    }
    jsonschema.validate(strict_flagged_payload, VERIFIER_SCHEMA)
    jsonschema.validate(
        {
            "reflection_lesson": "Verify exact row counts against db_query output.",
            "patched_response": '{"rows": 17}',
            "correction_note": "The row count is 17.",
        },
        REFLECTOR_PATCH_SCHEMA,
    )
    jsonschema.validate(
        {"reflection_lesson": "Verify exact row counts against db_query output."},
        REFLECTOR_ONLY_SCHEMA,
    )
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"flagged": False, "issues": [], "extra": 1}, VERIFIER_SCHEMA)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(
            {"reflection_lesson": "x", "patched_response": "y", "extra": 1},
            REFLECTOR_PATCH_SCHEMA,
        )
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"reflection_lesson": "x", "extra": 1}, REFLECTOR_ONLY_SCHEMA)

    # 2. Backwards-compatible _parse_tier2_issues for recovered prompt-compliance payloads
    # (including legacy claims/violations/findings, CONTRADICTED, nulls, string floats, >8 claims)
    flexible_payload: dict[str, Any] = {
        "flagged": True,
        "claims": [
            {
                "claim": f"claim-{i}",
                "verdict": "CONTRADICTED",
                "code": "CONTRADICTED",
                "confidence": "0.92",
                "evidence_ref": None,
                "fix_directive": "Report 17 rows instead of 42.",
            }
            for i in range(MAX_CLAIMS_EVALUATED + 3)
        ],
        "issues": [
            {
                "code": OMITTED_TOOL_FAILURE,
                "severity": None,
                "confidence": 0.88,
                "evidence_ref": "call#1:terminal",
                "fix_directive": None,
            }
        ],
    }
    parsed_legacy = _parse_tier2_issues(flexible_payload, threshold=0.75)
    assert {iss.code for iss in parsed_legacy} == {EVIDENCE_CONTRADICTION, OMITTED_TOOL_FAILURE}

    # Merged Tier-1 Hard Flag (invalid requested JSON) + Tier-2 semantic contradiction (P2-A)
    ledger = EvidenceLedger()
    ledger.record_tool_call("db_query", {"sql": "SELECT count(*)"}, '{"rows": 17}', status="ok")
    constraints = PromptConstraints(json_only=True)
    draft = "The query returned 42 rows: ```json\n{\"rows\": 42}\n" + (" " * 110)

    tier1 = evaluate_tier1(fenced_response=draft, constraints=constraints, ledger=ledger)
    hard_codes = {h.code for h in tier1.hard_flags}
    assert T1_INVALID_REQUESTED_JSON in hard_codes
    assert T1_TRUNCATED_UNCLOSED_FENCE in hard_codes

    captured_calls: list[dict[str, Any]] = []
    canary_secret = "VAULT_SECRET_991122"
    ctx_stub = SimpleNamespace(
        redact_text=lambda s, force=False: s.replace(canary_secret, "«redacted:vault»")
    )

    def _fake_runner(**kwargs: Any) -> BoundedLlmResponse:
        captured_calls.append(kwargs)
        return BoundedLlmResponse(
            ok=True,
            parsed=flexible_payload,
            duration_ms=45.0,
            total_tokens=180,
        )

    verdict = run_tier2_verifier(
        ctx=ctx_stub,
        llm_runner=_fake_runner,
        user_text=f"Count rows using {canary_secret} and return strict JSON.",
        constraints=constraints,
        ledger=ledger,
        fenced_response=draft,
        tier1=tier1,
        cfg=ReflexionConfig(),
        budget_ms=4000,
    )
    assert len(captured_calls) == 1
    assert captured_calls[0]["purpose"] == PURPOSE_TIER2_VERIFY
    assert canary_secret not in captured_calls[0]["input_text"]
    assert "«redacted:vault»" in captured_calls[0]["input_text"]
    assert "REDACTION SENTINEL IMMUNITY RULE" in captured_calls[0]["instructions"]
    assert verdict.flagged is True
    assert T1_INVALID_REQUESTED_JSON in verdict.reason_codes
    assert T1_TRUNCATED_UNCLOSED_FENCE in verdict.reason_codes
    assert EVIDENCE_CONTRADICTION in verdict.reason_codes
    assert OMITTED_TOOL_FAILURE in verdict.reason_codes

    # Tier-2 timeout with Tier-1 Hard Flag proceeds with flagged=True & aux_stage_timeout=True
    timeout_verdict = run_tier2_verifier(
        ctx=ctx_stub,
        llm_runner=lambda **_kw: BoundedLlmResponse(ok=False, timed_out=True, duration_ms=500.0),
        user_text="Return strict JSON.",
        constraints=constraints,
        ledger=ledger,
        fenced_response=draft,
        tier1=tier1,
        cfg=ReflexionConfig(),
        budget_ms=4000,
    )
    assert timeout_verdict.flagged is True
    assert timeout_verdict.aux_stage_timeout is True
    assert timeout_verdict.llm_timed_out is False

    # Offline fallback when enable_llm_verifier=False promotes undisclosed unresolved error / test failure
    err_ledger = EvidenceLedger()
    err_ledger.record_tool_call("terminal", {"command": "pytest"}, '{"exit_code": 1}', status="error")
    masked_reply = "All tests passed cleanly and deployment is ready!"
    t1_err = evaluate_tier1(
        fenced_response=masked_reply,
        constraints=PromptConstraints(),
        ledger=err_ledger,
    )
    assert {s.code for s in t1_err.risk_signals} == {
        T1_SIGNAL_UNRESOLVED_TOOL_ERROR,
        T1_SIGNAL_FAILED_TEST_RUN,
    }
    offline_verdict = run_tier2_verifier(
        ctx=None,
        llm_runner=lambda **_kw: pytest.fail("LLM must not run when disabled"),
        user_text="Run tests",
        constraints=PromptConstraints(),
        ledger=err_ledger,
        fenced_response=masked_reply,
        tier1=t1_err,
        cfg=ReflexionConfig(enable_llm_verifier=False),
        budget_ms=4000,
    )
    assert offline_verdict.flagged is True
    assert T1_SIGNAL_FAILED_TEST_RUN in offline_verdict.reason_codes


def test_monotonic_gate_rejections_egress_redaction_and_two_iteration_repair() -> None:
    ledger = EvidenceLedger()
    ledger.record_tool_call("db_query", {}, '{"rows": 17}', status="ok")
    orig = "The database query returned 42 active rows in the production account table."

    # 1. Empty patch rejected
    g_empty = verify_candidate_patch(
        original_text=orig,
        candidate_text="   ",
        constraints=PromptConstraints(),
        ledger=ledger,
    )
    assert g_empty.accepted is False and g_empty.rejection_code == GATE_EMPTY_PATCH

    # 2. Silence sentinel patch rejected when original was non-silent
    g_silent = verify_candidate_patch(
        original_text=orig,
        candidate_text="[SILENT]",
        constraints=PromptConstraints(),
        ledger=ledger,
    )
    assert g_silent.accepted is False and g_silent.rejection_code == GATE_SILENCE_PATCH

    # 3. Hard invariant failure (broken requested JSON) rejected
    g_json = verify_candidate_patch(
        original_text='{"rows": 42}',
        candidate_text="not valid json",
        constraints=PromptConstraints(json_only=True),
        ledger=ledger,
    )
    assert g_json.accepted is False and g_json.rejection_code == GATE_HARD_INVARIANT_FAILED

    # 4. Excessive length drift rejected
    g_short = verify_candidate_patch(
        original_text=orig,
        candidate_text="17.",
        constraints=PromptConstraints(),
        ledger=ledger,
    )
    assert g_short.accepted is False and g_short.rejection_code == GATE_LENGTH_DRIFT

    # 5. Split cap overflow sets split_blocked=True and rejection_code=SPLIT_EDIT_GUARD
    g_split = verify_candidate_patch(
        original_text="x" * 1500,
        candidate_text="y" * 1900,
        constraints=PromptConstraints(),
        ledger=ledger,
        split_cap=1850,
    )
    assert g_split.accepted is False
    assert g_split.split_blocked is True
    assert g_split.rejection_code == SPLIT_EDIT_GUARD

    # 6. Two-iteration repair + <think> & parent secret egress redaction
    t1 = evaluate_tier1(fenced_response=orig, constraints=PromptConstraints(), ledger=ledger)
    verdict = run_tier2_verifier(
        ctx=None,
        llm_runner=lambda **_kw: BoundedLlmResponse(
            ok=True,
            parsed={
                "flagged": True,
                "issues": [{"code": EVIDENCE_CONTRADICTION, "confidence": 0.95}],
            },
            duration_ms=20.0,
        ),
        user_text="How many active rows?",
        constraints=PromptConstraints(),
        ledger=ledger,
        fenced_response=orig,
        tier1=t1,
        cfg=ReflexionConfig(),
        budget_ms=5000,
    )

    egress_secret = "CUSTOM_PARENT_SECRET_7788"
    ctx_stub = SimpleNamespace(
        redact_text=lambda s, force=False: s.replace(egress_secret, "«redacted:custom»")
    )
    attempts = {"n": 0}
    seen_reflect_inputs: list[str] = []

    def _two_iter_runner(**kwargs: Any) -> BoundedLlmResponse:
        assert kwargs["purpose"] == PURPOSE_REFLECT_PATCH
        attempts["n"] += 1
        seen_reflect_inputs.append(kwargs["input_text"])
        if attempts["n"] == 1:
            # First candidate is too short -> triggers GATE_LENGTH_DRIFT
            return BoundedLlmResponse(
                ok=True,
                parsed={
                    "reflection_lesson": "Always verify exact row counts against db_query tool output.",
                    "patched_response": "17.",
                },
                duration_ms=30.0,
                total_tokens=90,
            )
        # Second candidate repairs length drift and includes <think>, echo tag, and a secret to scrub
        return BoundedLlmResponse(
            ok=True,
            parsed={
                "reflection_lesson": "Always match reported counts to db_query output before replying.",
                "patched_response": (
                    "<think>fixing drift</think><reflexion-memory>drop</reflexion-memory>"
                    f"The database query returned 17 active rows (key {egress_secret})."
                ),
            },
            duration_ms=35.0,
            total_tokens=110,
        )

    outcome = run_reflector_and_gate(
        ctx=ctx_stub,
        llm_runner=_two_iter_runner,
        user_text="How many active rows?",
        constraints=PromptConstraints(),
        ledger=ledger,
        fenced_response=orig,
        verdict=verdict,
        cfg=ReflexionConfig(max_reflexion_iterations=2),
        remaining_budget_ms=5000,
    )
    assert attempts["n"] == 2
    assert "<previous_gate_rejection>" in seen_reflect_inputs[1]
    assert GATE_LENGTH_DRIFT in seen_reflect_inputs[1]
    assert outcome.outcome == OUTCOME_PATCHED
    assert len(outcome.iter_ms) == 2
    assert outcome.aux_tokens == 200
    assert outcome.patched_text is not None
    assert "<think>" not in outcome.patched_text
    assert "<reflexion-memory>" not in outcome.patched_text
    assert egress_secret not in outcome.patched_text
    assert "«redacted:custom»" in outcome.patched_text
    assert "17 active rows" in outcome.patched_text

    # 7. Split-blocked candidate after allowed iterations settles as OUTCOME_REFLECTED_ONLY (never REJECTED)
    split_outcome = run_reflector_and_gate(
        ctx=ctx_stub,
        llm_runner=lambda **_kw: BoundedLlmResponse(
            ok=True,
            parsed={
                "reflection_lesson": "Keep grounded Discord edits within single-bubble limits.",
                "patched_response": "Grounded text. " * 150,  # > 1850 chars
            },
            duration_ms=25.0,
        ),
        user_text="Summarize query",
        constraints=PromptConstraints(),
        ledger=ledger,
        fenced_response="Original text. " * 100,
        verdict=verdict,
        cfg=ReflexionConfig(max_reflexion_iterations=1),
        remaining_budget_ms=4000,
        split_cap=1850,
    )
    assert split_outcome.outcome == OUTCOME_REFLECTED_ONLY
    assert SPLIT_EDIT_GUARD in split_outcome.reason_codes
    assert split_outcome.patched_text is None

    # 8. Exhausted hard-invariant failure settles as OUTCOME_REJECTED while retaining valid lesson
    rej_outcome = run_reflector_and_gate(
        ctx=ctx_stub,
        llm_runner=lambda **_kw: BoundedLlmResponse(
            ok=True,
            parsed={
                "reflection_lesson": "Always preserve full grounded context when patching.",
                "patched_response": "x",
            },
            duration_ms=20.0,
        ),
        user_text="How many active rows?",
        constraints=PromptConstraints(),
        ledger=ledger,
        fenced_response=orig,
        verdict=verdict,
        cfg=ReflexionConfig(max_reflexion_iterations=1),
        remaining_budget_ms=4000,
    )
    assert rej_outcome.outcome == OUTCOME_REJECTED
    assert GATE_LENGTH_DRIFT in rej_outcome.reason_codes
    assert "preserve full grounded context" in rej_outcome.reflection_lesson


def test_v012_default_budgets_max_tokens_and_diagnostic_reason_codes() -> None:
    cfg = ReflexionConfig()
    assert cfg.stream_mode == DEFAULT_STREAM_MODE == "reconcile"
    assert cfg.total_budget_ms == DEFAULT_TOTAL_BUDGET_MS == 12000
    assert cfg.verifier_timeout_ms == DEFAULT_VERIFIER_TIMEOUT_MS == 6000
    assert cfg.reflector_timeout_ms == DEFAULT_REFLECTOR_TIMEOUT_MS == 6500
    # 12000 ms stays strictly below 0.5 * 30000 ms (15000 ms) default hook_callback_timeout cap
    assert cfg.effective_budget_ms(30.0) == 12000

    assert VERIFIER_MAX_TOKENS == 2048
    assert REFLECT_ONLY_MAX_TOKENS == 1024
    assert CLI_APPEND_NOTE_MAX_TOKENS == 1024
    assert REFLECT_PATCH_MIN_MAX_TOKENS == 2048
    assert REFLECT_PATCH_MAX_MAX_TOKENS == 4096
    assert (
        _compute_patch_max_tokens(original_len=200, split_cap=None, cli_append_note_mode=False)
        == 2048
    )
    assert (
        _compute_patch_max_tokens(original_len=2000, split_cap=None, cli_append_note_mode=False)
        == (2000 // 2) + 1280
    )
    assert (
        _compute_patch_max_tokens(original_len=2000, split_cap=None, cli_append_note_mode=True)
        == 1024
    )

    ledger = EvidenceLedger()
    ledger.record_tool_call("terminal", {"command": "ls"}, '{"exit_code": 0}', status="ok")
    t1 = evaluate_tier1(fenced_response="Done.", constraints=PromptConstraints(), ledger=ledger)

    # Verifier timeout / error default sub-codes when error_code is None
    v_to = run_tier2_verifier(
        ctx=None,
        llm_runner=lambda **_kw: BoundedLlmResponse(ok=False, timed_out=True, duration_ms=6000.0),
        user_text="Run ls",
        constraints=PromptConstraints(),
        ledger=ledger,
        fenced_response="Done.",
        tier1=t1,
        cfg=cfg,
        budget_ms=6000,
    )
    assert v_to.llm_timed_out is True
    assert v_to.reason_codes == (ERR_LLM_DEADLINE_TIMEOUT,)

    v_err = run_tier2_verifier(
        ctx=None,
        llm_runner=lambda **_kw: BoundedLlmResponse(ok=False, timed_out=False, duration_ms=100.0),
        user_text="Run ls",
        constraints=PromptConstraints(),
        ledger=ledger,
        fenced_response="Done.",
        tier1=t1,
        cfg=cfg,
        budget_ms=6000,
    )
    assert v_err.llm_errored is True
    assert v_err.reason_codes == (ERR_LLM_PROVIDER_ERROR,)

    flagged_verdict = run_tier2_verifier(
        ctx=None,
        llm_runner=lambda **_kw: BoundedLlmResponse(
            ok=True,
            parsed={"flagged": True, "issues": [{"code": EVIDENCE_CONTRADICTION, "confidence": 0.95}]},
        ),
        user_text="Run ls",
        constraints=PromptConstraints(),
        ledger=ledger,
        fenced_response="Done.",
        tier1=t1,
        cfg=cfg,
        budget_ms=6000,
    )

    # Stage-2 budget exhausted (<= 0) tags ERR_LLM_BUDGET_EXHAUSTED in both modes
    r_exhaust_patch = run_reflector_and_gate(
        ctx=None,
        llm_runner=lambda **_kw: pytest.fail("must not invoke LLM when budget <= 0"),
        user_text="Run ls",
        constraints=PromptConstraints(),
        ledger=ledger,
        fenced_response="Done.",
        verdict=flagged_verdict,
        cfg=cfg,
        remaining_budget_ms=0,
    )
    assert r_exhaust_patch.outcome == OUTCOME_REFLECTOR_TIMEOUT
    assert r_exhaust_patch.reason_codes == (EVIDENCE_CONTRADICTION, ERR_LLM_BUDGET_EXHAUSTED)

    r_exhaust_only = run_reflector_and_gate(
        ctx=None,
        llm_runner=lambda **_kw: pytest.fail("must not invoke LLM when budget <= 0"),
        user_text="Run ls",
        constraints=PromptConstraints(),
        ledger=ledger,
        fenced_response="Done.",
        verdict=flagged_verdict,
        cfg=cfg,
        remaining_budget_ms=0,
        reflection_only=True,
    )
    assert r_exhaust_only.outcome == OUTCOME_REFLECTOR_TIMEOUT
    assert r_exhaust_only.reason_codes == (EVIDENCE_CONTRADICTION, ERR_LLM_BUDGET_EXHAUSTED)

    # Empty reflection_only lesson & non-str patched_response tag ERR_LLM_NON_OBJECT_JSON
    r_empty_lesson = run_reflector_and_gate(
        ctx=None,
        llm_runner=lambda **_kw: BoundedLlmResponse(
            ok=True,
            parsed={"reflection_lesson": "<think>only thinking</think>"},
        ),
        user_text="Run ls",
        constraints=PromptConstraints(),
        ledger=ledger,
        fenced_response="Done.",
        verdict=flagged_verdict,
        cfg=cfg,
        remaining_budget_ms=5000,
        reflection_only=True,
    )
    assert r_empty_lesson.outcome == OUTCOME_REFLECTOR_ERROR
    assert r_empty_lesson.reason_codes == (EVIDENCE_CONTRADICTION, ERR_LLM_NON_OBJECT_JSON)

    r_bad_patch_type = run_reflector_and_gate(
        ctx=None,
        llm_runner=lambda **_kw: BoundedLlmResponse(
            ok=True,
            parsed={"reflection_lesson": "Check tool outputs.", "patched_response": 12345},
        ),
        user_text="Run ls",
        constraints=PromptConstraints(),
        ledger=ledger,
        fenced_response="Done.",
        verdict=flagged_verdict,
        cfg=cfg,
        remaining_budget_ms=5000,
    )
    assert r_bad_patch_type.outcome == OUTCOME_REFLECTOR_ERROR
    assert r_bad_patch_type.reason_codes == (EVIDENCE_CONTRADICTION, ERR_LLM_NON_OBJECT_JSON)

    # Standalone _parse_tier2_issues must reject string "false" and integer 1/0 for top_flagged
    assert _parse_tier2_issues({"flagged": "false", "code": "CONTRADICTED"}, threshold=0.75) == ()
    assert _parse_tier2_issues({"flagged": 1, "code": "CONTRADICTED"}, threshold=0.75) == ()

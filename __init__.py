"""Hermes Reflexion Plugin — Grounded Post-Turn Self-Verification & Episodic Verbal Memory.

Implements Shinn et al. ("Reflexion: Language Agents with Verbal Reinforcement Learning",
arXiv:2303.11366v4, NeurIPS 2023) guarded against ungrounded intrinsic self-correction
(Huang et al., arXiv:2310.01798, ICLR 2024):

  - Two-tier Generic Grounding Verifier (``M_e``) over a redacted turn Evidence Ledger
  - Self-Reflection & Grounded Patcher (``M_sr``) with Monotonic Re-Verification Gate
  - Cross-interface delivery reconciliation (``reconcile``, ``hold``, ``observe_only``, ``async_audit``)
  - Session-scoped sliding-window (``Omega <= 3``) episodic verbal memory via ``pre_llm_call``
  - Closed 8-state KPI algebra, stage/iteration millisecond telemetry, ``/hermes-reflexion-stats``
    slash command, and ``hermes reflexion-stats`` CLI subcommand
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

try:
    from . import config as _config
    from . import constants as _constants
    from . import reporter as _reporter
    from . import runtime as _runtime
except ImportError:
    import config as _config  # type: ignore[no-redef]
    import constants as _constants  # type: ignore[no-redef]
    import reporter as _reporter  # type: ignore[no-redef]
    import runtime as _runtime  # type: ignore[no-redef]

__all__ = ["register"]


def register(ctx: Any) -> None:
    """Register auxiliary LLM slots, 8 narrow-signature hooks, unload cleanup, and stats commands."""
    call_with_supported_kwargs = _runtime.call_with_supported_kwargs
    register_aux_fn = getattr(ctx, "register_auxiliary_task", None)
    aux_tasks_registered = callable(register_aux_fn)
    if aux_tasks_registered:
        call_with_supported_kwargs(
            register_aux_fn,
            lambda **kw: ctx.register_auxiliary_task(
                _constants.AUX_TASK_VERIFIER,
                display_name="Reflexion Grounding Verifier",
                description=(
                    "Tier-2 structured atomic claim-vs-evidence grounding judge over the redacted "
                    "turn Evidence Ledger."
                ),
                **kw,
            ),
            optional_kwargs={
                "defaults": {"reasoning_effort": _constants.DEFAULT_VERIFIER_REASONING_EFFORT},
                "inherit_from": "background_review",
            },
        )
        call_with_supported_kwargs(
            register_aux_fn,
            lambda **kw: ctx.register_auxiliary_task(
                _constants.AUX_TASK_REFLECTOR,
                display_name="Reflexion Verbal Self-Reflector & Patcher",
                description=(
                    "Grounded response remediation and concise zero-PII episodic verbal reflection "
                    "synthesis."
                ),
                **kw,
            ),
            optional_kwargs={
                "defaults": {"reasoning_effort": _constants.DEFAULT_REFLECTOR_REASONING_EFFORT},
                "inherit_from": "background_review",
            },
        )

    cfg = _config.ReflexionConfig.from_ctx(ctx)
    wants_hold_stream = cfg.stream_mode == "hold"
    runtime = _runtime.ReflexionRuntime(
        ctx,
        registered_hold_stream=False,
        aux_tasks_registered=aux_tasks_registered,
    )

    # Exact 8 narrow-signature lifecycle hooks (hold_stream negotiated ONLY on transform_llm_output).
    ctx.register_hook("pre_llm_call", runtime.on_pre_llm_call)
    ctx.register_hook("post_tool_call", runtime.on_post_tool_call)
    ctx.register_hook("post_api_request", runtime.on_post_api_request)
    ctx.register_hook("pre_verify", runtime.on_pre_verify)
    _, accepted_hook_opts = call_with_supported_kwargs(
        ctx.register_hook,
        lambda **kw: ctx.register_hook(
            "transform_llm_output",
            runtime.on_transform_llm_output,
            **kw,
        ),
        optional_kwargs={"hold_stream": wants_hold_stream},
    )
    runtime.registered_hold_stream = wants_hold_stream and ("hold_stream" in accepted_hook_opts)
    runtime.emit_startup_log(cfg)
    ctx.register_hook("post_llm_call", runtime.on_post_llm_call)
    ctx.register_hook("on_session_end", runtime.on_session_end)
    ctx.register_hook("on_session_finalize", runtime.on_session_finalize)

    on_unload_fn = getattr(ctx, "on_unload", None)
    if callable(on_unload_fn):
        on_unload_fn(runtime.close)

    def _slash_reflexion_stats(raw_args: str = "") -> str:
        live_cfg = _config.ReflexionConfig.from_ctx(ctx)
        return _reporter.handle_slash_command(
            raw_args,
            default_data_dir=Path(ctx.state.data_dir),
            default_window=live_cfg.rolling_window,
            default_ttl_hours=live_cfg.memory_ttl_hours,
        )

    register_cmd_fn = getattr(ctx, "register_command", None)
    if callable(register_cmd_fn):
        call_with_supported_kwargs(
            register_cmd_fn,
            lambda **kw: ctx.register_command(
                "hermes-reflexion-stats",
                _slash_reflexion_stats,
                description=(
                    "Show Reflexion 8-state KPIs, stage/iteration latency percentiles, and memory stats"
                ),
                args_hint=(
                    "[summary|latency|reasons|memory|report] [--window N] [--platform NAME] "
                    "[--format text|md|json] [--export FILE]"
                ),
                **kw,
            ),
            optional_kwargs={
                "argument_mode": "text",
                "busy_policy": "dispatch",
            },
        )

    def _setup_cli(subparser: Any) -> None:
        _reporter.configure_report_arg_parser(subparser)

    def _run_cli(args: Any) -> int:
        live_cfg = _config.ReflexionConfig.from_ctx(ctx)
        argv = [str(getattr(args, "section", None) or "summary")]
        if getattr(args, "window", None) is not None:
            argv.append(f"--window={args.window}")
        if getattr(args, "platform", None) is not None:
            argv.append(f"--platform={args.platform}")
        if getattr(args, "fmt", None) is not None:
            argv.append(f"--format={args.fmt}")
        if getattr(args, "export", None) is not None:
            argv.append(f"--export={args.export}")
        if getattr(args, "data_dir", None) is not None:
            argv.append(f"--data-dir={args.data_dir}")
        result = _reporter.run_report_command(
            argv,
            default_data_dir=Path(ctx.state.data_dir),
            default_window=live_cfg.rolling_window,
            default_ttl_hours=live_cfg.memory_ttl_hours,
            restrict_export_to_data_dir=False,
        )
        if result.exit_code != 0:
            print(result.output, file=sys.stderr)
            return result.exit_code
        print(result.output)
        return 0

    register_cli_fn = getattr(ctx, "register_cli_command", None)
    if callable(register_cli_fn):
        call_with_supported_kwargs(
            register_cli_fn,
            lambda **kw: ctx.register_cli_command(
                "reflexion-stats",
                help="Reflexion 8-state KPI, stage/iteration latency, and episodic memory reporter",
                setup_fn=_setup_cli,
                handler_fn=_run_cli,
                **kw,
            ),
            optional_kwargs={
                "description": (
                    "Inspect zero-PII Reflexion grounding verification KPIs, p50/p95/max stage & "
                    "iteration timings, flag/skip reason breakdowns, and episodic verbal memory counts."
                ),
            },
        )

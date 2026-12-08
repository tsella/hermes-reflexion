"""End-to-end Hermes PluginManager, validate_plugin_dir, PM declaration, and security scan tests."""

from __future__ import annotations

import functools
import importlib
import inspect
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from constants import (
    AUX_TASK_REFLECTOR,
    AUX_TASK_VERIFIER,
    EVIDENCE_CONTRADICTION,
    PLUGIN_VERSION,
)


def test_validate_plugin_dir_pm_declaration_and_install_scan() -> None:
    """Verify official Hermes admission checks, host-isolation readiness, and security scan."""
    from hermes_cli.plugin_validate import validate_plugin_dir
    from hermes_cli.plugins_install_scan import scan_plugin
    from pm.plugin_declarations import read_python_declaration

    report = validate_plugin_dir(PLUGIN_DIR)
    assert report.ok is True, f"validate_plugin_dir failures: {report.failures}"
    assert report.failures == []
    assert report.warnings == []
    assert report.isolation is not None
    assert report.isolation["verdict"] == "host"
    assert report.isolation["host_ready"] is True
    assert report.isolation["reasons"] == []

    decl = read_python_declaration(PLUGIN_DIR)
    assert decl.installs_packages is False

    scan = scan_plugin(PLUGIN_DIR)
    non_low = [
        (f.severity, f.pattern_id, f.file, f.line)
        for f in scan.findings
        if f.severity != "low"
    ]
    assert scan.verdict == "safe", f"unexpected scan verdict={scan.verdict} findings={non_low}"
    assert non_low == []


def test_real_plugin_manager_discovery_narrow_hooks_and_end_to_end_dispatch(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Load hermes-reflexion through Hermes's real PluginManager against an isolated HERMES_HOME."""
    home = tmp_path / ".hermes"
    plugins_root = home / "plugins"
    plugins_root.mkdir(parents=True)
    (home / "config.yaml").write_text(
        "plugins:\n"
        "  enabled:\n"
        "    - hermes-reflexion\n"
        "  entries:\n"
        "    hermes-reflexion:\n"
        "      settings:\n"
        "        stream_mode: reconcile\n",
        encoding="utf-8",
    )
    shutil.copytree(
        PLUGIN_DIR,
        plugins_root / "hermes-reflexion",
        ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc", ".git"),
    )

    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    import hermes_constants

    importlib.reload(hermes_constants)
    plugins_mod = importlib.import_module("hermes_cli.plugins")

    orig_mgr = plugins_mod._plugin_manager
    mgr = plugins_mod.PluginManager()
    plugins_mod._plugin_manager = mgr
    try:
        mgr.discover_and_load(force=True)
        assert "hermes-reflexion" in mgr._plugins
        loaded = mgr._plugins["hermes-reflexion"]
        assert loaded.enabled is True
        assert loaded.error is None

        # Auxiliary tasks, slash command (busy_policy="dispatch"), and CLI subcommand registered
        assert AUX_TASK_VERIFIER in mgr._aux_tasks
        assert AUX_TASK_REFLECTOR in mgr._aux_tasks
        assert "hermes-reflexion-stats" in mgr._plugin_commands
        cmd_entry = mgr._plugin_commands["hermes-reflexion-stats"]
        assert cmd_entry["busy_policy"] == "dispatch"
        assert cmd_entry["argument_mode"] == "text"
        assert "reflexion-stats" in mgr._cli_commands

        # All 8 hooks registered, narrow signatures (no **kwargs, no conversation_history), unheld by default
        expected_hooks = (
            "pre_llm_call",
            "post_tool_call",
            "post_api_request",
            "pre_verify",
            "transform_llm_output",
            "post_llm_call",
            "on_session_end",
            "on_session_finalize",
        )
        assert mgr.holds_stream() is False
        for hook_name in expected_hooks:
            callbacks = mgr._hooks.get(hook_name) or []
            assert len(callbacks) == 1, f"expected 1 callback for {hook_name}"
            params = inspect.signature(callbacks[0]).parameters
            assert not any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ), f"{hook_name} must not use **kwargs"
            assert "conversation_history" not in params, (
                f"{hook_name} must not serialize conversation_history"
            )

        # Inject fake structured LLM onto the plugin's bound context to drive a full live hook turn
        transform_cb = mgr._hooks["transform_llm_output"][0]
        runtime_instance = transform_cb.__self__

        class _IntegrationLlm:
            def complete_structured(self, *, purpose: str = "", **_kw: Any) -> Any:
                if purpose == "tier2_verify":
                    return SimpleNamespace(
                        parsed={
                            "flagged": True,
                            "issues": [
                                {
                                    "code": EVIDENCE_CONTRADICTION,
                                    "confidence": 0.96,
                                    "evidence_ref": "call#1:terminal",
                                    "fix_directive": "State exit_code=0 and 12 passed tests.",
                                }
                            ],
                        },
                        usage={"total_tokens": 75},
                    )
                return SimpleNamespace(
                    parsed={
                        "reflection_lesson": "Report exact pytest pass counts from terminal output.",
                        "patched_response": "Test run succeeded with 12 passed tests.",
                    },
                    usage={"total_tokens": 95},
                )

        runtime_instance.ctx._llm = _IntegrationLlm()

        # Turn 1: Contradicted count patched via transform_llm_output + lesson stored
        pre1 = mgr.invoke_hook(
            "pre_llm_call",
            session_id="sess-e2e-1",
            task_id="task-1",
            turn_id="turn-e2e-1",
            user_message="Run pytest and report exact pass count.",
            conversation_history=[{"role": "user", "content": "heavy history ignored"}],
            model="claude-sonnet-4-6",
            platform="telegram",
        )
        assert pre1 == []

        mgr.invoke_hook(
            "post_tool_call",
            tool_name="terminal",
            args={"command": "pytest -q"},
            result='{"exit_code": 0, "output": "12 passed in 0.41s"}',
            session_id="sess-e2e-1",
            task_id="task-1",
            turn_id="turn-e2e-1",
            duration_ms=410,
            status="ok",
        )
        mgr.invoke_hook(
            "post_api_request",
            session_id="sess-e2e-1",
            task_id="task-1",
            turn_id="turn-e2e-1",
            usage={"prompt_tokens": 1200, "output_tokens": 60},
            model="claude-sonnet-4-6",
        )
        rewrites = mgr.invoke_hook(
            "transform_llm_output",
            response_text="Test run succeeded with 48 passed tests.",
            session_id="sess-e2e-1",
            model="claude-sonnet-4-6",
            platform="telegram",
            turn_id="turn-e2e-1",
        )
        assert rewrites == ["Test run succeeded with 12 passed tests."]

        mgr.invoke_hook(
            "post_llm_call",
            session_id="sess-e2e-1",
            task_id="task-1",
            turn_id="turn-e2e-1",
            user_message="Run pytest and report exact pass count.",
            assistant_response=rewrites[0],
            conversation_history=[{"role": "assistant", "content": rewrites[0]}],
            model="claude-sonnet-4-6",
            platform="telegram",
        )
        mgr.invoke_hook(
            "on_session_end",
            session_id="sess-e2e-1",
            task_id="task-1",
            turn_id="turn-e2e-1",
            completed=True,
            failed=False,
            interrupted=False,
        )

        # Turn 2 in same session receives injected <reflexion-memory> sidecar via pre_llm_call!
        pre2 = mgr.invoke_hook(
            "pre_llm_call",
            session_id="sess-e2e-1",
            task_id="task-2",
            turn_id="turn-e2e-2",
            user_message="What next?",
            model="claude-sonnet-4-6",
            platform="telegram",
        )
        assert len(pre2) == 1
        assert "<reflexion-memory>" in pre2[0]["context"]
        assert "Report exact pytest pass counts" in pre2[0]["context"]

        # Finalize session must return [] (callback returns strictly None, P2-3)
        fin_results = mgr.invoke_hook("on_session_finalize", session_id="sess-e2e-1")
        assert fin_results == []

        # Slash command /hermes-reflexion-stats returns valid JSON with partition_valid=True
        stats_json = json.loads(cmd_entry["handler"]("summary --format json"))
        assert stats_json["partition_valid"] is True
        assert stats_json["cumulative_kpis"]["patched"] == 1
        assert stats_json["cumulative_kpis"]["skipped"] == 1  # turn-e2e-2 settled on finalize
        assert stats_json["memory"]["active_lessons"] == 1
    finally:
        plugins_mod._plugin_manager = orig_mgr


def test_plugin_host_subprocess_isolation_end_to_end(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Load and dispatch hermes-reflexion inside a real ``plugins.isolation: host`` child process."""
    home = tmp_path / ".hermes"
    plugins_root = home / "plugins"
    plugins_root.mkdir(parents=True)
    (home / "config.yaml").write_text(
        "plugins:\n"
        "  isolation: host\n"
        "  enabled:\n"
        "    - hermes-reflexion\n"
        "  entries:\n"
        "    hermes-reflexion:\n"
        "      settings:\n"
        "        stream_mode: observe_only\n"
        "        enable_llm_verifier: false\n",
        encoding="utf-8",
    )
    shutil.copytree(
        PLUGIN_DIR,
        plugins_root / "hermes-reflexion",
        ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc", ".git"),
    )

    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    import hermes_constants

    importlib.reload(hermes_constants)
    cfg_mod = importlib.import_module("hermes_cli.config")
    if hasattr(cfg_mod, "clear_readonly_cache"):
        cfg_mod.clear_readonly_cache()
    plugins_mod = importlib.import_module("hermes_cli.plugins")

    orig_mgr = plugins_mod._plugin_manager
    mgr = plugins_mod.PluginManager()
    plugins_mod._plugin_manager = mgr
    try:
        mgr.discover_and_load(force=True)
        assert "hermes-reflexion" in mgr._plugins
        loaded = mgr._plugins["hermes-reflexion"]
        assert loaded.enabled is True
        assert loaded.error is None

        host = getattr(mgr, "_plugin_host_instance", None)
        assert host is not None and host.alive is True

        # Dispatch full turn lifecycle across the JSON-RPC subprocess boundary
        assert (
            mgr.invoke_hook(
                "pre_llm_call",
                session_id="sess-host-1",
                task_id="task-host-1",
                turn_id="turn-host-1",
                user_message="Check deployment status.",
                conversation_history=[{"role": "user", "content": "ignored over IPC"}],
                model="claude-sonnet-4-6",
                platform="telegram",
            )
            == []
        )
        mgr.invoke_hook(
            "post_tool_call",
            tool_name="terminal",
            args={"command": "echo ok"},
            result='{"exit_code": 0, "output": "ok"}',
            session_id="sess-host-1",
            task_id="task-host-1",
            turn_id="turn-host-1",
            duration_ms=15,
            status="ok",
        )
        assert (
            mgr.invoke_hook(
                "transform_llm_output",
                response_text="Deployment status is ok.",
                session_id="sess-host-1",
                model="claude-sonnet-4-6",
                platform="telegram",
                turn_id="turn-host-1",
            )
            == []
        )
        mgr.invoke_hook(
            "post_llm_call",
            session_id="sess-host-1",
            task_id="task-host-1",
            turn_id="turn-host-1",
            user_message="Check deployment status.",
            assistant_response="Deployment status is ok.",
            model="claude-sonnet-4-6",
            platform="telegram",
        )
        mgr.invoke_hook(
            "on_session_end",
            session_id="sess-host-1",
            task_id="task-host-1",
            turn_id="turn-host-1",
            completed=True,
        )
        assert mgr.invoke_hook("on_session_finalize", session_id="sess-host-1") == []

        cmd_handler = mgr._plugin_commands["hermes-reflexion-stats"]["handler"]
        stats = json.loads(cmd_handler("summary --format json"))
        assert stats["partition_valid"] is True
        assert stats["cumulative_kpis"]["turns_seen"] == 1
        assert stats["cumulative_kpis"]["clean"] == 1
    finally:
        unload_fn = getattr(mgr, "unload", None)
        if callable(unload_fn):
            try:
                unload_fn("hermes-reflexion")
            except Exception:
                pass
        host_inst = getattr(mgr, "_plugin_host_instance", None)
        if host_inst is not None and callable(getattr(host_inst, "shutdown", None)):
            host_inst.shutdown()
        plugins_mod._plugin_manager = orig_mgr


def _load_plugin_init_module() -> Any:
    """Import root ``__init__.py`` cleanly as a plugin entrypoint module."""
    spec = importlib.util.spec_from_file_location(
        "hermes_reflexion_compat_entry",
        PLUGIN_DIR / "__init__.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_legacy_in_process_plugin_context_without_busy_policy_or_newer_kwargs(
    tmp_path: Path,
) -> None:
    """Verify register(ctx) succeeds on pre-f476899bbd and older legacy PluginContext signatures."""
    assert PLUGIN_VERSION == "0.1.1"
    plugin_mod = _load_plugin_init_module()

    def _wrapped(fn: Any) -> Any:
        @functools.wraps(fn)
        def _inner(*args: Any, **kwargs: Any) -> Any:
            return fn(*args, **kwargs)

        return _inner

    # (A) Pre-2026-11-28 (pre-f476899bbd) PluginContext: has argument_mode, lacks busy_policy.
    class _PreBusyPolicyContext:
        def __init__(self, data_dir: Path) -> None:
            self.state = SimpleNamespace(data_dir=str(data_dir))
            self.aux_tasks: dict[str, dict[str, Any]] = {}
            self.hooks: dict[str, list[tuple[Any, bool]]] = {}
            self.commands: dict[str, dict[str, Any]] = {}
            self.cli_commands: dict[str, dict[str, Any]] = {}
            self.unload_callbacks: list[Any] = []
            self.register_command = _wrapped(self._register_command)

        def get_config(self, _key: str, default: Any = None) -> Any:
            return default

        def register_auxiliary_task(
            self,
            key: str,
            *,
            display_name: str,
            description: str,
            defaults: dict[str, Any] | None = None,
            inherit_from: str | None = None,
        ) -> None:
            self.aux_tasks[key] = {
                "display_name": display_name,
                "description": description,
                "defaults": defaults,
                "inherit_from": inherit_from,
            }

        def register_hook(self, hook_name: str, callback: Any, *, hold_stream: bool = False) -> None:
            self.hooks.setdefault(hook_name, []).append((callback, hold_stream))

        def on_unload(self, callback: Any) -> None:
            self.unload_callbacks.append(callback)

        def _register_command(
            self,
            name: str,
            handler: Any,
            description: str = "",
            args_hint: str = "",
            argument_mode: str | None = None,
        ) -> None:
            self.commands[name] = {
                "handler": handler,
                "description": description,
                "args_hint": args_hint,
                "argument_mode": argument_mode,
            }

        def register_cli_command(
            self,
            name: str,
            help: str,
            setup_fn: Any,
            handler_fn: Any = None,
            description: str = "",
        ) -> None:
            self.cli_commands[name] = {
                "help": help,
                "setup_fn": setup_fn,
                "handler_fn": handler_fn,
                "description": description,
            }

    ctx_pre_busy = _PreBusyPolicyContext(tmp_path / "pre_busy")
    plugin_mod.register(ctx_pre_busy)
    assert "hermes-reflexion-stats" in ctx_pre_busy.commands
    assert ctx_pre_busy.commands["hermes-reflexion-stats"]["argument_mode"] == "text"
    assert len(ctx_pre_busy.hooks) == 8
    assert len(ctx_pre_busy.unload_callbacks) == 1
    assert "reflexion-stats" in ctx_pre_busy.cli_commands
    parsed = json.loads(ctx_pre_busy.commands["hermes-reflexion-stats"]["handler"]("summary --format json"))
    assert parsed["partition_valid"] is True

    # (B) Minimal older PluginContext: lacks busy_policy, argument_mode, hold_stream, inherit_from,
    # register_cli_command(description=...), on_unload, AND complete_structured(task=...).
    class _LegacyLlmNoTask:
        def complete_structured(
            self,
            *,
            instructions: str,
            input: list[dict[str, Any]],
            json_schema: dict[str, Any] | None = None,
            schema_name: str | None = None,
            temperature: float | None = None,
            max_tokens: int | None = None,
            timeout: float | None = None,
        ) -> Any:
            _ = (instructions, input, json_schema, schema_name, temperature, max_tokens, timeout)
            return SimpleNamespace(parsed={"flagged": False}, usage={"total_tokens": 25})

    class _MinimalLegacyContext:
        def __init__(self, data_dir: Path) -> None:
            self.state = SimpleNamespace(data_dir=str(data_dir))
            self.llm = _LegacyLlmNoTask()
            self.aux_tasks: dict[str, dict[str, Any]] = {}
            self.hooks: dict[str, list[Any]] = {}
            self.commands: dict[str, dict[str, Any]] = {}
            self.cli_commands: dict[str, dict[str, Any]] = {}

        def get_config(self, key: str, default: Any = None) -> Any:
            return "hold" if key == "stream_mode" else default

        def register_auxiliary_task(self, key: str, *, display_name: str, description: str) -> None:
            self.aux_tasks[key] = {"display_name": display_name, "description": description}

        def register_hook(self, hook_name: str, callback: Any) -> None:
            self.hooks.setdefault(hook_name, []).append(callback)

        def register_command(
            self,
            name: str,
            handler: Any,
            description: str = "",
            args_hint: str = "",
        ) -> None:
            self.commands[name] = {
                "handler": handler,
                "description": description,
                "args_hint": args_hint,
            }

        def register_cli_command(
            self,
            name: str,
            help: str,
            setup_fn: Any,
            handler_fn: Any = None,
        ) -> None:
            self.cli_commands[name] = {"help": help, "setup_fn": setup_fn, "handler_fn": handler_fn}

    ctx_min = _MinimalLegacyContext(tmp_path / "minimal_legacy")
    plugin_mod.register(ctx_min)
    assert AUX_TASK_VERIFIER in ctx_min.aux_tasks
    assert AUX_TASK_REFLECTOR in ctx_min.aux_tasks
    assert "hermes-reflexion-stats" in ctx_min.commands
    assert "reflexion-stats" in ctx_min.cli_commands
    transform_cb = ctx_min.hooks["transform_llm_output"][0]
    runtime_min = transform_cb.__self__
    # Host lacked hold_stream, so registered_hold_stream MUST stay truthfully False even in 'hold' mode.
    assert runtime_min.registered_hold_stream is False

    # Drive a full turn through the legacy complete_structured(no task/purpose) path.
    ctx_min.hooks["pre_llm_call"][0](
        session_id="s-leg",
        turn_id="t-leg-1",
        user_message="Check status.",
        platform="telegram",
    )
    ctx_min.hooks["post_tool_call"][0](
        tool_name="terminal",
        args={"command": "echo ok"},
        result='{"exit_code": 0, "output": "ok"}',
        session_id="s-leg",
        turn_id="t-leg-1",
        status="ok",
    )
    assert (
        transform_cb(
            response_text="Status is ok.",
            session_id="s-leg",
            turn_id="t-leg-1",
            platform="telegram",
        )
        is None
    )


def test_remote_plugin_context_partial_proxy_unexpected_kwarg_fallback(tmp_path: Path) -> None:
    """Verify RemotePluginContext (*args, **kwargs) proxy retries cleanly on remote TypeError/RuntimeError."""
    from runtime import call_with_supported_kwargs

    plugin_mod = _load_plugin_init_module()

    class _RemoteParentSimulator:
        """Simulates parent PluginContext behind plugin_host_child.RemotePluginContext functools.partial."""

        def __init__(self, data_dir: Path) -> None:
            self.data_dir = str(data_dir)
            self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
            self.commands: dict[str, dict[str, Any]] = {}
            self.hooks: dict[str, list[Any]] = {}
            self.aux_tasks: list[str] = []
            self.cli_commands: list[str] = []

        def ctx_call(self, _plugin_key: str, method: str, *args: Any, **kwargs: Any) -> Any:
            self.calls.append((method, args, dict(kwargs)))
            if method == "get_config":
                key, default = args[0], (args[1] if len(args) > 1 else None)
                return "hold" if key == "stream_mode" else default
            if method == "register_auxiliary_task":
                if "inherit_from" in kwargs:
                    raise RuntimeError(
                        "TypeError: PluginContext.register_auxiliary_task() got an unexpected "
                        "keyword argument 'inherit_from'"
                    )
                self.aux_tasks.append(str(args[0]))
                return None
            if method == "register_hook":
                if "hold_stream" in kwargs:
                    raise TypeError(
                        "PluginContext.register_hook() got an unexpected keyword argument 'hold_stream'"
                    )
                self.hooks.setdefault(str(args[0]), []).append(args[1])
                return None
            if method == "register_command":
                if "busy_policy" in kwargs:
                    raise RuntimeError(
                        "TypeError: PluginContext.register_command() got an unexpected "
                        "keyword argument 'busy_policy'"
                    )
                self.commands[str(args[0])] = {"handler": args[1], **kwargs}
                return None
            if method == "register_cli_command":
                if "description" in kwargs:
                    raise RuntimeError(
                        "TypeError: PluginContext.register_cli_command() got an unexpected "
                        "keyword argument 'description'"
                    )
                self.cli_commands.append(str(args[0]))
                return None
            raise AttributeError(method)

    class _FakeRemotePluginContext:
        def __init__(self, sim: _RemoteParentSimulator) -> None:
            self._sim = sim
            self.state = SimpleNamespace(data_dir=sim.data_dir)

        def __getattr__(self, name: str) -> Any:
            if name.startswith("_") or name == "on_unload":
                raise AttributeError(name)
            return functools.partial(self._sim.ctx_call, "hermes-reflexion", name)

    sim = _RemoteParentSimulator(tmp_path / "remote_legacy")
    remote_ctx = _FakeRemotePluginContext(sim)
    plugin_mod.register(remote_ctx)

    assert sim.aux_tasks == [AUX_TASK_VERIFIER, AUX_TASK_REFLECTOR]
    assert len(sim.hooks) == 8
    assert "hermes-reflexion-stats" in sim.commands
    # Only 'busy_policy' was rejected; 'argument_mode' was preserved on the retry!
    assert sim.commands["hermes-reflexion-stats"]["argument_mode"] == "text"
    assert "busy_policy" not in sim.commands["hermes-reflexion-stats"]
    assert sim.cli_commands == ["reflexion-stats"]

    transform_cb = sim.hooks["transform_llm_output"][0]
    assert transform_cb.__self__.registered_hold_stream is False

    # Unrelated internal TypeErrors (non-optional kwarg or value type errors) MUST never be masked.
    def _buggy_callee(**_kw: Any) -> None:
        raise RuntimeError("TypeError: inner_helper() got an unexpected keyword argument 'internal_bug'")

    with pytest.raises(RuntimeError, match="internal_bug"):
        call_with_supported_kwargs(
            _buggy_callee,
            lambda **kw: _buggy_callee(**kw),
            optional_kwargs={"busy_policy": "dispatch"},
        )


"""End-to-end Hermes PluginManager, validate_plugin_dir, PM declaration, and security scan tests."""

from __future__ import annotations

import dataclasses
import functools
import importlib
import inspect
import json
import logging
import os
import shutil
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = TESTS_DIR.parent
for _p in (TESTS_DIR, PLUGIN_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from conftest import teardown_plugin_manager

from constants import (
    ASYNC_EDIT_IN_PLACE,
    ASYNC_EDIT_PERSISTED,
    ASYNC_FOLLOWUP_NON_DELIVERABLE,
    AUX_TASK_REFLECTOR,
    AUX_TASK_VERIFIER,
    CLI_PATCH_STYLES,
    CORRECTION_SCOPES,
    DEFAULT_REFLECTOR_REASONING_EFFORT,
    DEFAULT_STREAM_MODE,
    DEFAULT_VERIFIER_REASONING_EFFORT,
    ERR_LLM_BUDGET_EXHAUSTED,
    ERR_LLM_CIRCUIT_OPEN,
    ERR_LLM_DEADLINE_TIMEOUT,
    ERR_LLM_EMPTY_OUTPUT,
    ERR_LLM_JSON_INVALID,
    ERR_LLM_JSON_TRUNCATED,
    ERR_LLM_NON_OBJECT_JSON,
    ERR_LLM_PROVIDER_ERROR,
    ERR_LLM_SCHEMA_INVALID,
    ERR_LLM_THINK_TRUNCATED,
    ERR_LLM_UNAVAILABLE,
    EVIDENCE_CONTRADICTION,
    LOGGER_NAME,
    OUTCOME_CLEAN,
    OUTCOME_PATCHED,
    OUTCOME_REFLECTED_ONLY,
    OUTCOME_REFLECTOR_TIMEOUT,
    OUTCOME_SKIPPED,
    OUTCOME_VERIFIER_ERROR,
    OUTCOME_VERIFIER_TIMEOUT,
    PLUGIN_VERSION,
    SKIP_NO_GROUNDING_SURFACE,
    STREAM_MODES,
    VERIFIER_MAX_TOKENS,
    VERIFIER_SCHEMA,
)


def _clear_hermes_config_caches(cfg_mod: Any) -> None:
    """Clear Hermes's real in-process YAML config caches."""
    for cache_attr in ("_LOAD_CONFIG_CACHE", "_RAW_CONFIG_CACHE", "_LAST_EXPANDED_CONFIG_BY_PATH"):
        cache_obj = getattr(cfg_mod, cache_attr, None)
        if isinstance(cache_obj, dict):
            cache_obj.clear()
    ms_mod = sys.modules.get("hermes_cli.managed_scope")
    ms_cache = getattr(ms_mod, "_CONFIG_CACHE", None) if ms_mod is not None else None
    if isinstance(ms_cache, dict):
        ms_cache.clear()


def _require_hermes_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    home: Path | None = None,
) -> tuple[Any, Any]:
    """Import Hermes plugin/config runtime with actionable scratch-venv diagnostics and hermetic state."""
    try:
        import jsonschema as _jsonschema  # noqa: F401
        import ruamel.yaml as _ruamel_yaml  # noqa: F401

        cfg_mod = importlib.import_module("hermes_cli.config")
        plugins_mod = importlib.import_module("hermes_cli.plugins")
    except ModuleNotFoundError as exc:
        pytest.fail(
            f"Hermes integration test runtime dependency missing ({exc.name!r}). "
            "Run via '<hermes-agent>/scripts/run_tests.sh <hermes-reflexion>/tests -q' "
            "(or set PYTHONPATH=<hermes-agent> in a venv with 'ruamel.yaml' and 'jsonschema' installed).",
            pytrace=False,
        )

    target_home = home if home is not None else (tmp_path / ".hermes")
    os_home = tmp_path / "os-home"
    empty_bundled = tmp_path / "bundled"
    os_home.mkdir(parents=True, exist_ok=True)
    target_home.mkdir(parents=True, exist_ok=True)
    empty_bundled.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("HOME", str(os_home))
    if sys.platform == "win32":
        monkeypatch.setenv("USERPROFILE", str(os_home))
    monkeypatch.setenv("HERMES_HOME", str(target_home))
    monkeypatch.setattr(plugins_mod, "get_bundled_plugins_dir", lambda: empty_bundled)

    _clear_hermes_config_caches(cfg_mod)
    plugins_mod._plugin_manager = None
    by_home = getattr(plugins_mod, "_plugin_managers_by_home", None)
    if isinstance(by_home, dict):
        by_home.clear()
    return cfg_mod, plugins_mod


_ALLOWED_PRIVATE_IMPORT_MODULES: frozenset[str] = frozenset({
    "gateway.session_context",
    "gateway.plugin_messages",
    "gateway.run",
})


def _assert_only_allowed_private_imports(warnings: list[str]) -> None:
    """Parse every ``; ``-separated ``<file>:<line> <module>`` hit and enforce strict seam isolation."""
    for warning in warnings:
        assert warning.startswith("private core imports"), f"unexpected validation warning: {warning!r}"
        _, sep, remainder = warning.partition("): ")
        assert sep == "): ", f"malformed private-import warning: {warning!r}"
        hits_body = remainder.split(". Use ctx.*", 1)[0].strip()
        hits = [item.strip() for item in hits_body.split("; ") if item.strip()]
        assert hits, f"empty private-import hit list: {warning!r}"
        for hit in hits:
            assert not hit.startswith("and "), f"truncated private-import warning hit: {hit!r}"
            loc, sp, target_mod = hit.partition(" ")
            rel_file, colon, line_no = loc.rpartition(":")
            assert sp == " ", f"malformed private-import entry: {hit!r}"
            assert colon == ":", f"missing line separator in entry: {hit!r}"
            assert line_no.isdigit(), f"non-numeric line number in entry: {hit!r}"
            assert rel_file == "async_delivery.py", (
                f"private core import leaked outside async_delivery.py: {hit!r}"
            )
            assert target_mod in _ALLOWED_PRIVATE_IMPORT_MODULES, (
                f"disallowed private core import module in {hit!r}"
            )


def test_validate_plugin_dir_pm_declaration_and_install_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify official Hermes admission checks, schema parity, host-isolation readiness, and security scan."""
    _require_hermes_runtime(tmp_path, monkeypatch)
    import hermes_yaml as yaml
    from hermes_cli.plugin_validate import validate_plugin_dir
    from hermes_cli.plugins_install_scan import scan_plugin
    from pm.plugin_declarations import read_python_declaration

    from config import ReflexionConfig

    report = validate_plugin_dir(PLUGIN_DIR)
    assert report.ok is True, f"validate_plugin_dir failures: {report.failures}"
    assert report.failures == []
    _assert_only_allowed_private_imports(report.warnings)

    # Verify the private-import parser itself rejects leaks in runtime.py or unapproved gateway modules.
    with pytest.raises(AssertionError, match=r"outside async_delivery\.py"):
        _assert_only_allowed_private_imports(
            [
                "private core imports (catalog rule 9): "
                "async_delivery.py:10 gateway.run; runtime.py:42 gateway.run. Use ctx.*"
            ]
        )
    with pytest.raises(AssertionError, match="disallowed private core import"):
        _assert_only_allowed_private_imports(
            [
                "private core imports (catalog rule 9): "
                "async_delivery.py:10 gateway.platforms.base. Use ctx.*"
            ]
        )

    assert report.isolation is not None
    assert report.isolation["verdict"] == "host"
    assert report.isolation["host_ready"] is True
    assert report.isolation["reasons"] == []

    # ReflexionConfig <-> plugin.yaml config_schema parity check
    manifest = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    schema = manifest["config_schema"]
    default_cfg = ReflexionConfig()
    cfg_fields = dataclasses.fields(ReflexionConfig)
    assert set(schema.keys()) == {f.name for f in cfg_fields}
    type_name_by_py: dict[type, str] = {bool: "bool", int: "int", float: "float", str: "str"}
    for fld in cfg_fields:
        val = getattr(default_cfg, fld.name)
        entry = schema[fld.name]
        assert entry["type"] == type_name_by_py[type(val)], f"type mismatch on {fld.name}"
        assert entry["default"] == val, f"default mismatch on {fld.name}"
        assert isinstance(entry.get("description"), str)
        assert entry["description"].strip()
    assert tuple(schema["stream_mode"]["choices"]) == STREAM_MODES
    assert "async_edit" in schema["stream_mode"]["description"]
    assert tuple(schema["correction_scope"]["choices"]) == CORRECTION_SCOPES
    assert tuple(schema["cli_stream_patch_style"]["choices"]) == CLI_PATCH_STYLES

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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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

    cfg_mod, plugins_mod = _require_hermes_runtime(tmp_path, monkeypatch, home=home)

    orig_mgr = plugins_mod._plugin_manager
    mgr = plugins_mod.PluginManager()
    plugins_mod._plugin_manager = mgr
    try:
        mgr.discover_and_load(force=True)
        assert "hermes-reflexion" in mgr._plugins
        loaded = mgr._plugins["hermes-reflexion"]
        assert loaded.error is None, f"hermes-reflexion failed to load: {loaded.error}"
        assert loaded.enabled is True

        # Auxiliary tasks (asymmetric v0.1.4 reasoning_effort defaults), slash command, and CLI subcommand
        assert AUX_TASK_VERIFIER in mgr._aux_tasks
        assert AUX_TASK_REFLECTOR in mgr._aux_tasks
        assert mgr._aux_tasks[AUX_TASK_VERIFIER]["defaults"] == {
            "reasoning_effort": DEFAULT_VERIFIER_REASONING_EFFORT,
        }
        assert mgr._aux_tasks[AUX_TASK_REFLECTOR]["defaults"] == {
            "reasoning_effort": DEFAULT_REFLECTOR_REASONING_EFFORT,
        }
        assert (
            mgr._aux_tasks[AUX_TASK_VERIFIER]["defaults"]
            is not mgr._aux_tasks[AUX_TASK_REFLECTOR]["defaults"]
        )
        assert mgr._aux_tasks[AUX_TASK_VERIFIER]["inherit_from"] == "background_review"
        assert mgr._aux_tasks[AUX_TASK_REFLECTOR]["inherit_from"] == "background_review"

        from agent.auxiliary_client import _get_task_extra_body
        from agent.auxiliary_task_config import _get_auxiliary_task_config

        # 1. Zero-config (no auxiliary: block in config.yaml): verifier disables thinking ("none"),
        # reflector requests concise thinking ("low").
        assert _get_task_extra_body(AUX_TASK_VERIFIER) == {"reasoning": {"enabled": False}}
        assert _get_task_extra_body(AUX_TASK_REFLECTOR) == {
            "reasoning": {"enabled": True, "effort": "low"},
        }

        # 2-5. Operator config.yaml shapes across _layer_over_inherited & background_review inheritance;
        # restore base config & caches cleanly afterwards.
        cfg_file = home / "config.yaml"
        base_cfg_yaml = cfg_file.read_text(encoding="utf-8")
        try:
            # 2. UI/picker "reset to auto" empty-placeholder shape: _layer_over_inherited drops ""
            # placeholders when pinned is False, preserving plugin defaults ("none" / "low")!
            cfg_file.write_text(
                base_cfg_yaml
                + "\nauxiliary:\n"
                + "  reflexion_verifier:\n"
                + "    provider: auto\n"
                + '    model: ""\n'
                + '    base_url: ""\n'
                + '    api_key: ""\n'
                + '    reasoning_effort: ""\n'
                + "  reflexion_reflector:\n"
                + "    provider: auto\n"
                + '    model: ""\n'
                + '    base_url: ""\n'
                + '    api_key: ""\n'
                + '    reasoning_effort: ""\n',
                encoding="utf-8",
            )
            _clear_hermes_config_caches(cfg_mod)
            assert _get_task_extra_body(AUX_TASK_VERIFIER) == {"reasoning": {"enabled": False}}
            assert _get_task_extra_body(AUX_TASK_REFLECTOR) == {
                "reasoning": {"enabled": True, "effort": "low"},
            }

            # 3. Explicit effort override on unpinned slot -> overrides to "medium".
            cfg_file.write_text(
                base_cfg_yaml
                + "\nauxiliary:\n"
                + "  reflexion_verifier:\n"
                + "    reasoning_effort: medium\n",
                encoding="utf-8",
            )
            _clear_hermes_config_caches(cfg_mod)
            assert _get_task_extra_body(AUX_TASK_VERIFIER) == {
                "reasoning": {"enabled": True, "effort": "medium"},
            }
            assert _get_task_extra_body(AUX_TASK_REFLECTOR) == {
                "reasoning": {"enabled": True, "effort": "low"},
            }

            # 4. Explicit pinned route without reasoning_effort follows pinned route cleanly without
            # cross-route leakage, while explicit reasoning_effort ("none" or "medium") on that pinned
            # route applies directly to the pinned route.
            cfg_file.write_text(
                base_cfg_yaml
                + "\nauxiliary:\n"
                + "  background_review:\n"
                + "    base_url: https://bg-only.example/v1\n"
                + "    api_key: sk-bg-not-leaked\n"
                + "  reflexion_verifier:\n"
                + "    provider: openrouter\n"
                + "    model: google/gemini-3-flash\n",
                encoding="utf-8",
            )
            _clear_hermes_config_caches(cfg_mod)
            pinned_cfg = _get_auxiliary_task_config(AUX_TASK_VERIFIER)
            assert pinned_cfg["provider"] == "openrouter"
            assert pinned_cfg["model"] == "google/gemini-3-flash"
            assert "base_url" not in pinned_cfg
            assert "api_key" not in pinned_cfg
            assert _get_task_extra_body(AUX_TASK_VERIFIER) == {}

            cfg_file.write_text(
                base_cfg_yaml
                + "\nauxiliary:\n"
                + "  reflexion_verifier:\n"
                + "    provider: openrouter\n"
                + "    model: google/gemini-3-flash\n"
                + "    reasoning_effort: none\n",
                encoding="utf-8",
            )
            _clear_hermes_config_caches(cfg_mod)
            assert _get_task_extra_body(AUX_TASK_VERIFIER) == {"reasoning": {"enabled": False}}

            cfg_file.write_text(
                base_cfg_yaml
                + "\nauxiliary:\n"
                + "  reflexion_verifier:\n"
                + "    provider: openrouter\n"
                + "    model: google/gemini-3-flash\n"
                + "    reasoning_effort: medium\n",
                encoding="utf-8",
            )
            _clear_hermes_config_caches(cfg_mod)
            assert _get_task_extra_body(AUX_TASK_VERIFIER) == {
                "reasoning": {"enabled": True, "effort": "medium"},
            }

            # 5. allow_task_override: true + auxiliary.background_review.reasoning_effort: high:
            # {**base, **_defaults} inherits background_review's route while keeping reflexion_verifier
            # at "none" and reflexion_reflector at "low" unless overridden on auxiliary.reflexion_*!
            cfg_file.write_text(
                "plugins:\n"
                "  enabled:\n"
                "    - hermes-reflexion\n"
                "  entries:\n"
                "    hermes-reflexion:\n"
                "      llm:\n"
                "        allow_task_override: true\n"
                "      settings:\n"
                "        stream_mode: reconcile\n"
                "auxiliary:\n"
                "  background_review:\n"
                "    provider: openrouter\n"
                "    model: anthropic/claude-sonnet-4-6\n"
                "    reasoning_effort: high\n",
                encoding="utf-8",
            )
            _clear_hermes_config_caches(cfg_mod)
            inherited_ver_cfg = _get_auxiliary_task_config(AUX_TASK_VERIFIER)
            inherited_ref_cfg = _get_auxiliary_task_config(AUX_TASK_REFLECTOR)
            assert inherited_ver_cfg["provider"] == "openrouter"
            assert inherited_ver_cfg["model"] == "anthropic/claude-sonnet-4-6"
            assert inherited_ver_cfg["reasoning_effort"] == "none"
            assert inherited_ref_cfg["provider"] == "openrouter"
            assert inherited_ref_cfg["model"] == "anthropic/claude-sonnet-4-6"
            assert inherited_ref_cfg["reasoning_effort"] == "low"
            assert _get_task_extra_body(AUX_TASK_VERIFIER) == {"reasoning": {"enabled": False}}
            assert _get_task_extra_body(AUX_TASK_REFLECTOR) == {
                "reasoning": {"enabled": True, "effort": "low"},
            }

            # Overriding reasoning_effort on auxiliary.reflexion_verifier itself wins over _defaults
            # while still inheriting background_review's provider/model route!
            cfg_file.write_text(
                "plugins:\n"
                "  enabled:\n"
                "    - hermes-reflexion\n"
                "  entries:\n"
                "    hermes-reflexion:\n"
                "      llm:\n"
                "        allow_task_override: true\n"
                "      settings:\n"
                "        stream_mode: reconcile\n"
                "auxiliary:\n"
                "  background_review:\n"
                "    provider: openrouter\n"
                "    model: anthropic/claude-sonnet-4-6\n"
                "    reasoning_effort: high\n"
                "  reflexion_verifier:\n"
                "    reasoning_effort: high\n",
                encoding="utf-8",
            )
            _clear_hermes_config_caches(cfg_mod)
            overridden_ver_cfg = _get_auxiliary_task_config(AUX_TASK_VERIFIER)
            assert overridden_ver_cfg["provider"] == "openrouter"
            assert overridden_ver_cfg["model"] == "anthropic/claude-sonnet-4-6"
            assert _get_task_extra_body(AUX_TASK_VERIFIER) == {
                "reasoning": {"enabled": True, "effort": "high"},
            }
            assert _get_task_extra_body(AUX_TASK_REFLECTOR) == {
                "reasoning": {"enabled": True, "effort": "low"},
            }
        finally:
            cfg_file.write_text(base_cfg_yaml, encoding="utf-8")
            _clear_hermes_config_caches(cfg_mod)

        assert _get_task_extra_body(AUX_TASK_VERIFIER) == {"reasoning": {"enabled": False}}
        assert _get_task_extra_body(AUX_TASK_REFLECTOR) == {
            "reasoning": {"enabled": True, "effort": "low"},
        }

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
        if hasattr(runtime_instance.ctx, "update_assistant_message"):
            assert len(rewrites) == 1
            assert rewrites[0].startswith("Test run succeeded with 12 passed tests.\n\n♻️ corrected in ")
            assert rewrites[0].endswith("ms")
        else:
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
        teardown_plugin_manager(plugins_mod, mgr)
        plugins_mod._plugin_manager = orig_mgr
        _clear_hermes_config_caches(cfg_mod)


def test_plugin_host_subprocess_isolation_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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

    cfg_mod, plugins_mod = _require_hermes_runtime(tmp_path, monkeypatch, home=home)

    orig_mgr = plugins_mod._plugin_manager
    mgr = plugins_mod.PluginManager()
    plugins_mod._plugin_manager = mgr
    host: Any = None
    try:
        mgr.discover_and_load(force=True)
        assert "hermes-reflexion" in mgr._plugins
        loaded = mgr._plugins["hermes-reflexion"]
        assert loaded.error is None, f"hermes-reflexion host-isolated load failed: {loaded.error}"
        assert loaded.enabled is True
        # Under plugins.isolation: host, plugin code must execute out-of-process only.
        assert not any(
            name == "hermes_plugins.hermes_reflexion"
            or name.startswith("hermes_plugins.hermes_reflexion")
            for name in sys.modules
        )

        host = getattr(mgr, "_plugin_host_instance", None)
        assert host is not None
        assert host.alive is True

        # Asymmetric auxiliary reasoning_effort defaults must cross the JSON-RPC subprocess boundary intact
        assert AUX_TASK_VERIFIER in mgr._aux_tasks
        assert AUX_TASK_REFLECTOR in mgr._aux_tasks
        assert mgr._aux_tasks[AUX_TASK_VERIFIER]["defaults"] == {"reasoning_effort": "none"}
        assert mgr._aux_tasks[AUX_TASK_REFLECTOR]["defaults"] == {"reasoning_effort": "low"}
        assert mgr._aux_tasks[AUX_TASK_VERIFIER]["inherit_from"] == "background_review"
        assert mgr._aux_tasks[AUX_TASK_REFLECTOR]["inherit_from"] == "background_review"

        from agent.auxiliary_client import _get_task_extra_body

        assert _get_task_extra_body(AUX_TASK_VERIFIER) == {"reasoning": {"enabled": False}}
        assert _get_task_extra_body(AUX_TASK_REFLECTOR) == {
            "reasoning": {"enabled": True, "effort": "low"},
        }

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
        teardown_plugin_manager(plugins_mod, mgr)
        plugins_mod._plugin_manager = orig_mgr
        _clear_hermes_config_caches(cfg_mod)
    if host is not None:
        assert host.alive is False


def _load_plugin_init_module() -> Any:
    """Import root ``__init__.py`` cleanly as a plugin entrypoint module."""
    spec = importlib.util.spec_from_file_location(
        "hermes_reflexion_compat_entry",
        PLUGIN_DIR / "__init__.py",
    )
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_legacy_in_process_plugin_context_without_busy_policy_or_newer_kwargs(
    tmp_path: Path,
) -> None:
    """Verify register(ctx) succeeds on pre-f476899bbd and older legacy PluginContext signatures."""
    assert PLUGIN_VERSION == "0.2.0"
    assert DEFAULT_VERIFIER_REASONING_EFFORT == "none"
    assert DEFAULT_REFLECTOR_REASONING_EFFORT == "low"
    plugin_mod = _load_plugin_init_module()

    def _wrapped(fn: Any) -> Any:
        @functools.wraps(fn)
        def _inner(*args: Any, **kwargs: Any) -> Any:
            return fn(*args, **kwargs)

        return _inner

    # (A) Pre-2026-11-28 (pre-f476899bbd) PluginContext: has argument_mode & defaults,
    # lacks busy_policy & inherit_from.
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
        ) -> None:
            self.aux_tasks[key] = {
                "display_name": display_name,
                "description": description,
                "defaults": defaults,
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
    assert ctx_pre_busy.aux_tasks[AUX_TASK_VERIFIER]["defaults"] == {"reasoning_effort": "none"}
    assert ctx_pre_busy.aux_tasks[AUX_TASK_REFLECTOR]["defaults"] == {"reasoning_effort": "low"}
    assert (
        ctx_pre_busy.aux_tasks[AUX_TASK_VERIFIER]["defaults"]
        is not ctx_pre_busy.aux_tasks[AUX_TASK_REFLECTOR]["defaults"]
    )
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

        def __init__(self, data_dir: Path, *, reject_defaults: bool = False) -> None:
            self.data_dir = str(data_dir)
            self.reject_defaults = reject_defaults
            self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
            self.commands: dict[str, dict[str, Any]] = {}
            self.hooks: dict[str, list[Any]] = {}
            self.aux_tasks: list[str] = []
            self.aux_task_kwargs: dict[str, dict[str, Any]] = {}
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
                if self.reject_defaults and "defaults" in kwargs:
                    raise RuntimeError(
                        "TypeError: PluginContext.register_auxiliary_task() got an unexpected "
                        "keyword argument 'defaults'"
                    )
                task_key = str(args[0])
                self.aux_tasks.append(task_key)
                self.aux_task_kwargs[task_key] = dict(kwargs)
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
    # 'inherit_from' was stripped on remote retry while asymmetric 'defaults' were preserved intact!
    assert sim.aux_task_kwargs[AUX_TASK_VERIFIER]["defaults"] == {"reasoning_effort": "none"}
    assert "inherit_from" not in sim.aux_task_kwargs[AUX_TASK_VERIFIER]
    assert sim.aux_task_kwargs[AUX_TASK_REFLECTOR]["defaults"] == {"reasoning_effort": "low"}
    assert "inherit_from" not in sim.aux_task_kwargs[AUX_TASK_REFLECTOR]
    assert len(sim.hooks) == 8

    # Also verify a minimal remote parent rejecting BOTH 'inherit_from' and 'defaults' degrades cleanly.
    sim_no_defaults = _RemoteParentSimulator(tmp_path / "remote_no_defaults", reject_defaults=True)
    plugin_mod.register(_FakeRemotePluginContext(sim_no_defaults))
    assert sim_no_defaults.aux_tasks == [AUX_TASK_VERIFIER, AUX_TASK_REFLECTOR]
    assert "defaults" not in sim_no_defaults.aux_task_kwargs[AUX_TASK_VERIFIER]
    assert "defaults" not in sim_no_defaults.aux_task_kwargs[AUX_TASK_REFLECTOR]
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


def test_v012_reasoning_model_think_recovery_schema_coercion_and_diagnostic_codes(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression suite for v0.1.2 zero-config reasoning models via real make_plugin_llm_for_test."""
    _, plugins_mod = _require_hermes_runtime(tmp_path, monkeypatch)
    real_get_aux_tasks = plugins_mod.get_plugin_auxiliary_tasks
    monkeypatch.setattr(plugins_mod, "get_plugin_auxiliary_tasks", list)

    from agent.plugin_llm import _TrustPolicy, make_plugin_llm_for_test

    from reporter import handle_slash_command
    from runtime import ReflexionRuntime
    from storage import read_jsonl_tail
    from telemetry import TelemetryManager, verify_kpi_partition

    raw_reply: dict[str, Any] = {
        "text": "",
        "tokens": 0,
        "exc": None,
        "sleep_s": 0.0,
        "seen_kwargs": [],
    }

    def _sync_caller(**kw: Any) -> tuple[str, str, Any]:
        raw_reply["seen_kwargs"].append(kw)
        if raw_reply["sleep_s"] > 0:
            time.sleep(raw_reply["sleep_s"])
        if raw_reply["exc"] is not None:
            raise raw_reply["exc"]
        resp = SimpleNamespace(
            model="reasoning-frontier-v1",
            choices=[SimpleNamespace(message=SimpleNamespace(content=raw_reply["text"]))],
            usage=SimpleNamespace(
                prompt_tokens=1000,
                completion_tokens=max(0, int(raw_reply["tokens"]) - 1000),
                total_tokens=int(raw_reply["tokens"]),
            ),
        )
        return ("openrouter", "reasoning-frontier-v1", resp)

    real_plugin_llm = make_plugin_llm_for_test(
        plugin_id="hermes-reflexion",
        policy=_TrustPolicy(plugin_id="hermes-reflexion"),
        sync_caller=_sync_caller,
    )

    cfg_overrides: dict[str, Any] = {"kpi_log_interval_turns": 0, "stream_mode": "reconcile"}
    data_dir = tmp_path / "v012_data"
    ctx = SimpleNamespace(
        state=SimpleNamespace(data_dir=str(data_dir)),
        get_config=lambda k, d=None: cfg_overrides.get(k, d),
        redact_text=lambda s, force=False: s,
        fork_origin=lambda: "",
        in_delegated_child=lambda: False,
        session_source=lambda: "cli",
        llm=real_plugin_llm,
    )
    # aux_tasks_registered=False mirrors zero-config main-model routing without global _aux_tasks state
    rt = ReflexionRuntime(ctx, registered_hold_stream=False, aux_tasks_registered=False)
    caplog.set_level(logging.WARNING, logger=LOGGER_NAME)

    def _drive_turn(turn_id: str, draft: str = "Service check returned 12 healthy nodes.") -> str | None:
        rt.on_pre_llm_call(session_id="s-v012", turn_id=turn_id, user_message="Check nodes", platform="cli")
        rt.on_post_tool_call(
            tool_name="terminal",
            args={"command": "kubectl get nodes"},
            result='{"exit_code": 0, "output": "12 healthy nodes"}',
            session_id="s-v012",
            turn_id=turn_id,
            status="ok",
        )
        out = rt.on_transform_llm_output(
            response_text=draft,
            session_id="s-v012",
            turn_id=turn_id,
            platform="cli",
        )
        rt.on_post_llm_call(
            session_id="s-v012",
            turn_id=turn_id,
            assistant_response=out or draft,
            platform="cli",
        )
        rt.on_session_end(session_id="s-v012", turn_id=turn_id, completed=True)
        return out

    # 1. Reasoning model emitting unfenced <think>...</think>\n{"flagged": false, "issues": []}
    # Verify real PluginLlm returns parsed=None, content_type="text", usage.total_tokens=4200,
    # and ReflexionRuntime recovers outcome="clean" with aux_tokens=4200 and max_tokens=2048!
    think_clean_text = (
        "<think>Checking <evidence_ledger_digest>: call#1 returned 12 healthy nodes. "
        "Draft says 12 healthy nodes -> SUPPORTED.</think>\n"
        '{"flagged": false, "issues": []}'
    )
    raw_reply.update(text=think_clean_text, tokens=4200, exc=None, sleep_s=0.0)
    probe = real_plugin_llm.complete_structured(
        instructions="Verify claims",
        input=[{"type": "text", "text": "sample"}],
        json_schema=VERIFIER_SCHEMA,
        schema_name="reflexion.verifier",
    )
    assert probe.parsed is None
    assert probe.content_type == "text"
    assert probe.usage.total_tokens == 4200

    raw_reply["seen_kwargs"].clear()
    assert _drive_turn("t-think-clean") is None
    assert raw_reply["seen_kwargs"][-1]["max_tokens"] == VERIFIER_MAX_TOKENS == 2048

    events = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=10)
    assert events[-1]["outcome"] == OUTCOME_CLEAN
    assert events[-1]["aux_tokens"] == 4200
    assert events[-1]["codes"] == []

    # 2. Prompt-compliance model emitting {"flagged": false} (missing "issues") or extra "claims": [...]
    # Real PluginLlm raises ValueError from jsonschema.ValidationError; runtime recovers clean!
    for idx, prompt_compliant_json in enumerate(
        (
            '{"flagged": false}',
            '{"flagged": false, "claims": [{"claim": "12 nodes", "verdict": "SUPPORTED"}]}',
        )
    ):
        raw_reply.update(text=prompt_compliant_json, tokens=1800, exc=None, sleep_s=0.0)
        with pytest.raises(ValueError, match="did not match schema"):
            real_plugin_llm.complete_structured(
                instructions="Verify claims",
                input=[{"type": "text", "text": "sample"}],
                json_schema=VERIFIER_SCHEMA,
                schema_name="reflexion.verifier",
            )
        assert _drive_turn(f"t-prompt-comp-{idx}") is None
        ev = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
        assert ev["outcome"] == OUTCOME_CLEAN
        assert ev["codes"] == []

    # Also verify <think>-wrapped flagged verifier + <thinking>-wrappedprose/fenced reflector patch!
    call_step = {"n": 0}

    def _two_stage_think_caller(**_kw: Any) -> tuple[str, str, Any]:
        call_step["n"] += 1
        if call_step["n"] == 1:
            txt = (
                "<think>Draft claims 99 nodes, ledger shows 12.</think>\n"
                'Note: found 1 mismatch ({"detail": "count"}).\n'
                '{"flagged": "true", "claims": [{"verdict": "CONTRADICTED", "confidence": "0.94", '
                '"fix_directive": "Report 12 healthy nodes."}]}'
            )
            toks = 2600
        else:
            txt = (
                "<thinking>Drafting grounded replacement.</thinking>\n"
                "```json\n"
                '{"reflection_lesson": "Match node counts strictly to kubectl output.", '
                '"patched_response": "Service check returned 12 healthy nodes.", '
                '"corrections": ["Service check returned 12 healthy nodes."]}\n'
                "```"
            )
            toks = 2900
        resp = SimpleNamespace(
            model="reasoning-frontier-v1",
            choices=[SimpleNamespace(message=SimpleNamespace(content=txt))],
            usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=toks - 1000, total_tokens=toks),
        )
        return ("openrouter", "reasoning-frontier-v1", resp)

    ctx.llm = make_plugin_llm_for_test(
        plugin_id="hermes-reflexion",
        policy=_TrustPolicy(plugin_id="hermes-reflexion"),
        sync_caller=_two_stage_think_caller,
    )
    assert (
        _drive_turn("t-think-patched", draft="Service check returned 99 healthy nodes.")
        == "Service check returned 12 healthy nodes."
    )
    ev_patch = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
    assert ev_patch["outcome"] == OUTCOME_PATCHED
    assert ev_patch["aux_tokens"] == 5500
    assert EVIDENCE_CONTRADICTION in ev_patch["codes"]
    ctx.llm = real_plugin_llm

    # 3. Empty output ("", aux_tokens=3100) -> verifier_error with ERR_LLM_EMPTY_OUTPUT across
    # telemetry.jsonl, kpi_snapshot.json (by_reason_code), WARNING log, and /hermes-reflexion-stats reasons
    caplog.clear()
    raw_reply.update(text="", tokens=3100, exc=None, sleep_s=0.0)
    assert _drive_turn("t-empty-out") is None
    ev_empty = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
    assert ev_empty["outcome"] == OUTCOME_VERIFIER_ERROR
    assert ev_empty["aux_tokens"] == 3100
    assert ev_empty["codes"] == [ERR_LLM_EMPTY_OUTPUT]
    snap = TelemetryManager(data_dir).read_snapshot()
    assert snap["by_reason_code"][ERR_LLM_EMPTY_OUTPUT] == 1
    assert any(
        "outcome=verifier_error" in rec.getMessage() and ERR_LLM_EMPTY_OUTPUT in rec.getMessage()
        for rec in caplog.records
    )
    reasons_text = handle_slash_command("reasons", default_data_dir=data_dir)
    assert ERR_LLM_EMPTY_OUTPUT in reasons_text

    # 4. Unclosed <think>Checking claims... (even with draft JSON inside thought!) -> ERR_LLM_THINK_TRUNCATED
    for trunc_idx, unclosed_think_payload in enumerate(
        (
            '<think>Should I output {"flagged": false, "issues": []}? Wait, call#1 failed...',
            '<think>Step 1 ok.</think>\n<thinking>Maybe {"flagged": false, "issues": []}? Wait...',
            'Let me verify:\n<think>```json\n{"flagged": false, "issues": []}\n``` wait...',
        )
    ):
        raw_reply.update(
            text=unclosed_think_payload,
            tokens=2048,
            exc=None,
            sleep_s=0.0,
        )
        assert _drive_turn(f"t-think-trunc-{trunc_idx}") is None
        ev_think_trunc = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
        assert ev_think_trunc["outcome"] == OUTCOME_VERIFIER_ERROR
        assert ev_think_trunc["codes"] == [ERR_LLM_THINK_TRUNCATED]

    # Also verify a fenced ```json draft inside a CLOSED <think>...</think> block never overrides
    # the real post-</think> JSON conclusion (even though PluginLlm._strip_code_fences picks first fence)!
    fenced_draft_in_closed_think = (
        "<think>Initial hypothesis:\n```json\n"
        '{"flagged": true, "issues": [{"code": "EVIDENCE_CONTRADICTION", "confidence": 0.99, '
        '"evidence_ref": "call#1:terminal", "fix_directive": "wrong scratchpad draft"}]}\n'
        "```\nWait — re-checking call#1, 12 healthy nodes is accurate!</think>\n"
        '{"flagged": false, "issues": []}'
    )
    raw_reply.update(text=fenced_draft_in_closed_think, tokens=1900, exc=None, sleep_s=0.0)
    assert _drive_turn("t-fenced-draft-inside-closed-think") is None
    ev_closed_fence = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
    assert ev_closed_fence["outcome"] == OUTCOME_CLEAN
    assert ev_closed_fence["codes"] == []

    # 4b. Valid JSON mentioning literal "<think" inside string values (with or without leading
    # closed <think>...</think> block, or split "<think>" / "</think>" across JSON fields) MUST NOT
    # be falsely rejected as ERR_LLM_THINK_TRUNCATED!
    from runtime import _recover_or_classify_structured_output

    for prefix in ("", "<think>Checked ledger carefully.</think>\n"):
        valid_patch_with_think_literal = (
            prefix
            + '{"reflection_lesson": "Preserve markdown examples accurately without fabricating outputs.", '
            '"patched_response": "The tag <think is stripped on egress across all surfaces."}'
        )
        recovered_patch, _, err_code = _recover_or_classify_structured_output(
            SimpleNamespace(text=valid_patch_with_think_literal, parsed=None),
            schema_name="reflexion.reflect_patch",
        )
        assert err_code is None
        assert recovered_patch is not None
        assert (
            recovered_patch["patched_response"]
            == "The tag <think is stripped on egress across all surfaces."
        )

    split_tag_verifier_json = (
        "<think>Found contradiction.</think>\n"
        '{"flagged": true, "issues": [{"code": "EVIDENCE_CONTRADICTION", "confidence": 0.95, '
        '"evidence_ref": "call#1:<think>", "fix_directive": "Remove stray </think> reference."}]}'
    )
    recovered_ver, _, ver_err = _recover_or_classify_structured_output(
        SimpleNamespace(text=split_tag_verifier_json, parsed=None),
        schema_name="reflexion.verifier",
    )
    assert ver_err is None
    assert recovered_ver is not None
    assert recovered_ver["flagged"] is True

    # 4c. Leading unbalanced quote prose before <think>, reverse/tail conclusion JSON precedence,
    # and "corrections" normalization on "reflexion.reflect_patch".
    unbalanced_prose_before_think = (
        '[see "note] <think>{"flagged": true, "issues": [{"code": "EVIDENCE_CONTRADICTION", '
        '"confidence": 0.99, "evidence_ref": "c1", "fix_directive": "scratchpad"}]}</think> '
        '{"flagged": false, "issues": []}'
    )
    rec_unbalanced, _, err_unbalanced = _recover_or_classify_structured_output(
        SimpleNamespace(text=unbalanced_prose_before_think, parsed=None),
        schema_name="reflexion.verifier",
    )
    assert err_unbalanced is None
    assert rec_unbalanced is not None
    assert rec_unbalanced["flagged"] is False

    leading_illustrative_then_conclusion = (
        'Initial draft had {"flagged": true, "issues": [{"code": "EVIDENCE_CONTRADICTION", '
        '"confidence": 0.99, "evidence_ref": "c1", "fix_directive": "wrong"}]}; '
        're-checking ledger, final verdict is:\n{"flagged": false, "issues": []}'
    )
    rec_tail, _, err_tail = _recover_or_classify_structured_output(
        SimpleNamespace(text=leading_illustrative_then_conclusion, parsed=None),
        schema_name="reflexion.verifier",
    )
    assert err_tail is None
    assert rec_tail is not None
    assert rec_tail["flagged"] is False

    rec_str_corr, _, err_str_corr = _recover_or_classify_structured_output(
        SimpleNamespace(
            text='{"reflection_lesson": "L", "patched_response": "P", "corrections": "42 nodes."}',
            parsed=None,
        ),
        schema_name="reflexion.reflect_patch",
    )
    assert err_str_corr is None
    assert rec_str_corr is not None
    assert rec_str_corr["corrections"] == ["42 nodes."]

    rec_mixed_corr, _, err_mixed_corr = _recover_or_classify_structured_output(
        SimpleNamespace(
            text='{"reflection_lesson": "L", "patched_response": "P", "corrections": ["a", 7, "b"]}',
            parsed=None,
        ),
        schema_name="reflexion.reflect_patch",
    )
    assert err_mixed_corr is None
    assert rec_mixed_corr is not None
    assert rec_mixed_corr["corrections"] == ["a", "b"]

    rec_bad_corr, _, err_bad_corr = _recover_or_classify_structured_output(
        SimpleNamespace(
            text='{"reflection_lesson": "L", "patched_response": "P", "corrections": 123}',
            parsed=None,
        ),
        schema_name="reflexion.reflect_patch",
    )
    assert rec_bad_corr is None
    assert err_bad_corr == ERR_LLM_SCHEMA_INVALID

    # End-to-end reflect_patch via real make_plugin_llm_for_test where <think>...</think> precedes
    # unfenced JSON whose patched_response contains literal "<think" (and fenced code snippet).
    lit_step = {"n": 0}

    def _literal_think_in_patch_caller(**_kw: Any) -> tuple[str, str, Any]:
        lit_step["n"] += 1
        if lit_step["n"] == 1:
            txt = (
                "<think>Draft says 99 nodes, ledger shows 12.</think>\n"
                '{"flagged": true, "issues": [{"code": "EVIDENCE_CONTRADICTION", '
                '"confidence": 0.96, "evidence_ref": "call#1:terminal", '
                '"fix_directive": "Report 12 healthy nodes."}]}'
            )
        else:
            txt = (
                "<think>Preserving literal <think explanation while fixing node count.</think>\n"
                '{"reflection_lesson": "Preserve markdown examples accurately without fabricating outputs.", '
                '"patched_response": "Service check returned 12 healthy nodes. '
                'The tag <think is stripped on egress."}'
            )
        resp = SimpleNamespace(
            model="reasoning-frontier-v1",
            choices=[SimpleNamespace(message=SimpleNamespace(content=txt))],
            usage=SimpleNamespace(prompt_tokens=800, completion_tokens=400, total_tokens=1200),
        )
        return ("openrouter", "reasoning-frontier-v1", resp)

    ctx.llm = make_plugin_llm_for_test(
        plugin_id="hermes-reflexion",
        policy=_TrustPolicy(plugin_id="hermes-reflexion"),
        sync_caller=_literal_think_in_patch_caller,
    )
    assert (
        _drive_turn(
            "t-literal-think-in-json",
            draft="Service check returned 99 healthy nodes. The tag <think is stripped on egress.",
        )
        == "Service check returned 12 healthy nodes. The tag <think is stripped on egress."
    )
    ctx.llm = real_plugin_llm

    # 5. Mid-JSON truncation -> ERR_LLM_JSON_TRUNCATED (plus ERR_LLM_JSON_INVALID & ERR_LLM_NON_OBJECT_JSON)
    raw_reply.update(
        text='{"flagged": true, "issues": [{"code": "EVIDENCE_',
        tokens=2048,
        exc=None,
        sleep_s=0.0,
    )
    assert _drive_turn("t-json-trunc") is None
    ev_json_trunc = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
    assert ev_json_trunc["outcome"] == OUTCOME_VERIFIER_ERROR
    assert ev_json_trunc["codes"] == [ERR_LLM_JSON_TRUNCATED]

    raw_reply.update(text="Unable to verify response at this time.", tokens=400, exc=None, sleep_s=0.0)
    assert _drive_turn("t-json-invalid") is None
    assert read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]["codes"] == [ERR_LLM_JSON_INVALID]

    raw_reply.update(text="<think>done</think>\n[1, 2, 3]", tokens=400, exc=None, sleep_s=0.0)
    assert _drive_turn("t-non-object") is None
    assert read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]["codes"] == [ERR_LLM_NON_OBJECT_JSON]

    # Plain integer flagged=1 in a JSON object must NOT coerce to bool True -> ERR_LLM_SCHEMA_INVALID
    raw_reply.update(text='<think>done</think>\n{"flagged": 1, "issues": []}', tokens=400, exc=None)
    assert _drive_turn("t-int-flagged") is None
    assert read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]["codes"] == [ERR_LLM_SCHEMA_INVALID]

    # 6. Nested schema ValidationError ({"flagged": True, "issues": [{"code": 123}]})
    # settles as verifier_error with ERR_LLM_SCHEMA_INVALID.
    raw_reply.update(
        text='{"flagged": true, "issues": [{"code": 123}]}',
        tokens=500,
        exc=None,
        sleep_s=0.0,
    )
    assert _drive_turn("t-schema-invalid") is None
    ev_schema = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
    assert ev_schema["outcome"] == OUTCOME_VERIFIER_ERROR
    assert ev_schema["codes"] == [ERR_LLM_SCHEMA_INVALID]

    # Deterministic 4-case PluginLlm._check_task trust-gate matrix (real PluginLlmTrustError)
    # & provider RuntimeError zero-PII guard:
    import runtime as runtime_mod

    installed_aux_registry = [
        {"key": "reflexion_verifier", "plugin": "hermes-reflexion"},
        {"key": "reflexion_reflector", "plugin": "hermes-reflexion"},
        {"key": "sim_evolver", "plugin": "hermes-sim-guard"},
        {"key": "sim_reviewer", "plugin": "hermes-sim-guard"},
    ]
    rt_task_gate = ReflexionRuntime(ctx, registered_hold_stream=False, aux_tasks_registered=True)

    def _drive_task_gate_turn(turn_id: str) -> dict[str, Any]:
        raw_reply.update(
            text='{"flagged": false, "issues": []}',
            tokens=100,
            exc=None,
            sleep_s=0.0,
        )
        raw_reply["seen_kwargs"].clear()
        rt_task_gate.on_pre_llm_call(
            session_id="s-trust", turn_id=turn_id, user_message="Check", platform="cli"
        )
        rt_task_gate.on_post_tool_call(
            tool_name="terminal",
            result='{"exit_code": 0}',
            session_id="s-trust",
            turn_id=turn_id,
            status="ok",
        )
        assert (
            rt_task_gate.on_transform_llm_output(
                response_text="12 healthy nodes.",
                session_id="s-trust",
                turn_id=turn_id,
                platform="cli",
            )
            is None
        )
        rt_task_gate.on_post_llm_call(
            session_id="s-trust",
            turn_id=turn_id,
            assistant_response="12 healthy nodes.",
            platform="cli",
        )
        rt_task_gate.on_session_end(session_id="s-trust", turn_id=turn_id, completed=True)
        return read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]

    try:
        # (a) Built-in auxiliary task key ("compression") without allow_task_override —
        # denied even when get_plugin_auxiliary_tasks contains the installed 4-task registry.
        monkeypatch.setattr(
            "hermes_cli.plugins.get_plugin_auxiliary_tasks",
            lambda: list(installed_aux_registry),
        )
        runtime_mod.AUX_TASK_VERIFIER = "compression"
        ev_builtin = _drive_task_gate_turn("t-trust-builtin")
        assert ev_builtin["outcome"] == OUTCOME_VERIFIER_ERROR
        assert ev_builtin["codes"] == [ERR_LLM_UNAVAILABLE]
        assert len(raw_reply["seen_kwargs"]) == 0

        # (b) Foreign plugin auxiliary task key ("sim_reviewer", owned by hermes-sim-guard).
        runtime_mod.AUX_TASK_VERIFIER = "sim_reviewer"
        ev_foreign = _drive_task_gate_turn("t-trust-foreign")
        assert ev_foreign["outcome"] == OUTCOME_VERIFIER_ERROR
        assert ev_foreign["codes"] == [ERR_LLM_UNAVAILABLE]
        assert len(raw_reply["seen_kwargs"]) == 0

        # (c) Unregistered plugin task key ("reflexion_verifier"):
        # verify BOTH explicit empty registry [] AND real un-mocked get_plugin_auxiliary_tasks()
        # against the isolated empty HERMES_HOME (never leaking ambient ~/.hermes/plugins).
        runtime_mod.AUX_TASK_VERIFIER = AUX_TASK_VERIFIER
        monkeypatch.setattr(plugins_mod, "get_plugin_auxiliary_tasks", list)
        ev_unreg_pinned = _drive_task_gate_turn("t-trust-unregistered-pinned")
        assert ev_unreg_pinned["outcome"] == OUTCOME_VERIFIER_ERROR
        assert ev_unreg_pinned["codes"] == [ERR_LLM_UNAVAILABLE]
        assert len(raw_reply["seen_kwargs"]) == 0

        monkeypatch.setattr(plugins_mod, "get_plugin_auxiliary_tasks", real_get_aux_tasks)
        assert real_get_aux_tasks() == []
        ev_unreg_real = _drive_task_gate_turn("t-trust-unregistered-real-discovery")
        assert ev_unreg_real["outcome"] == OUTCOME_VERIFIER_ERROR
        assert ev_unreg_real["codes"] == [ERR_LLM_UNAVAILABLE]
        assert len(raw_reply["seen_kwargs"]) == 0

        # (d) Owned plugin task key ("reflexion_verifier" with installed 4-task registry).
        monkeypatch.setattr(
            plugins_mod,
            "get_plugin_auxiliary_tasks",
            lambda: list(installed_aux_registry),
        )
        ev_owned = _drive_task_gate_turn("t-trust-owned")
        assert ev_owned["outcome"] == OUTCOME_CLEAN
        assert ev_owned["codes"] == []
        assert len(raw_reply["seen_kwargs"]) == 1
        assert raw_reply["seen_kwargs"][-1]["task"] == "reflexion_verifier"
    finally:
        runtime_mod.AUX_TASK_VERIFIER = AUX_TASK_VERIFIER
        monkeypatch.setattr(plugins_mod, "get_plugin_auxiliary_tasks", list)

    secret_exc_canary = "UPSTREAM_RAW_SECRET_BODY_9911"
    raw_reply.update(text="", tokens=0, exc=RuntimeError(secret_exc_canary), sleep_s=0.0)
    assert _drive_turn("t-provider-err") is None
    assert read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]["codes"] == [ERR_LLM_PROVIDER_ERROR]
    assert secret_exc_canary not in "\n".join(rec.getMessage() for rec in caplog.records)

    # 7a. Deadline timeout -> verifier_timeout with ERR_LLM_DEADLINE_TIMEOUT
    cfg_overrides["verifier_timeout_ms"] = 500
    rt._cfg_cache.invalidate()
    raw_reply.update(text="", tokens=0, exc=TimeoutError("provider deadline"), sleep_s=0.0)
    assert _drive_turn("t-deadline-to") is None
    ev_to = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
    assert ev_to["outcome"] == OUTCOME_VERIFIER_TIMEOUT
    assert ev_to["codes"] == [ERR_LLM_DEADLINE_TIMEOUT]

    # 7b. Saturated worker semaphore / open circuit -> verifier_timeout with ERR_LLM_CIRCUIT_OPEN
    held_slots = 0
    while rt._inflight_llm_sem.acquire(blocking=False):
        held_slots += 1
    try:
        assert _drive_turn("t-circuit-sem") is None
    finally:
        for _ in range(held_slots):
            rt._inflight_llm_sem.release()
    ev_circ = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
    assert ev_circ["outcome"] == OUTCOME_VERIFIER_TIMEOUT
    assert ev_circ["codes"] == [ERR_LLM_CIRCUIT_OPEN]

    # Reset circuit strikes and test Stage-2 budget exhaustion -> reflector_timeout
    # with ERR_LLM_BUDGET_EXHAUSTED.
    rt._circuits.clear()
    cfg_overrides.update({"total_budget_ms": 1250, "verifier_timeout_ms": 1500})
    rt._cfg_cache.invalidate()
    flagged_valid = json.dumps(
        {
            "flagged": True,
            "issues": [
                {
                    "code": EVIDENCE_CONTRADICTION,
                    "confidence": 0.95,
                    "evidence_ref": "call#1:terminal",
                    "fix_directive": "Report 12 healthy nodes.",
                }
            ],
        }
    )
    # Stage-1 verifier gets stage_budget_ms = 1250 - 250 = 1000 ms; 0.36s pre-redact + 0.91s LLM
    # completes Stage-1 cleanly (< 1000 ms) while total turn elapsed (1270 ms) >= 1250 ms budget!
    ctx.redact_text = lambda s, force=False: (time.sleep(0.36) or s)
    raw_reply.update(text=flagged_valid, tokens=900, exc=None, sleep_s=0.91)
    assert _drive_turn("t-stage2-exhaust", draft="Service check returned 99 healthy nodes.") is None
    ctx.redact_text = lambda s, force=False: s
    ev_exhaust = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
    assert ev_exhaust["outcome"] == OUTCOME_REFLECTOR_TIMEOUT
    assert ev_exhaust["codes"] == [EVIDENCE_CONTRADICTION, ERR_LLM_BUDGET_EXHAUSTED]

    final_snap = TelemetryManager(data_dir).read_snapshot()
    assert verify_kpi_partition(final_snap["kpis"]) is True

    # 8. Episodic memory reason_code NEVER records ERR_LLM_* diagnostic tokens even if
    # _persist_lesson_safely is passed ERR_LLM_* or verdict.reason_codes is empty!
    from episodic_memory import EpisodicMemoryStore
    from verifier import VerificationVerdict

    rt._persist_lesson_safely(
        ctx_for_redact=ctx,
        data_dir=data_dir,
        session_id="s-mem-err-guard",
        platform="cli",
        tool_names=("terminal",),
        reason_code=ERR_LLM_DEADLINE_TIMEOUT,
        raw_lesson="Always verify command exit status before reporting completion.",
        cfg=rt._cfg_cache.get(ctx, data_dir).cfg,
    )

    # Also test 2-iteration _run_verification_pipeline with empty verdict.reason_codes where
    # iter 1 produces a valid lesson (gate-rejected) and iter 2 fails with TimeoutError:
    cfg_overrides.update(
        {"total_budget_ms": 12000, "verifier_timeout_ms": 6000, "max_reflexion_iterations": 2}
    )
    rt._cfg_cache.invalidate()
    rt._circuits.clear()
    orig_run_t2 = runtime_mod.run_tier2_verifier
    iter_step = {"n": 0}

    def _empty_codes_flagged_verifier(**_kw: Any) -> VerificationVerdict:
        return VerificationVerdict(
            flagged=True,
            issues=(),
            reason_codes=(),
            tier1_ms=0.2,
            verifier_ms=10.0,
            used_llm=True,
        )

    def _iter1_lesson_iter2_timeout(**_kw: Any) -> tuple[str, str, Any]:
        iter_step["n"] += 1
        if iter_step["n"] == 1:
            txt = json.dumps(
                {
                    "reflection_lesson": "Verify exact node counts against kubectl output every turn.",
                    "patched_response": "x",  # fails GATE_LENGTH_DRIFT -> triggers iter 2
                    "corrections": ["The node count differs from the kubectl output."],
                }
            )
            resp = SimpleNamespace(
                model="reasoning-frontier-v1",
                choices=[SimpleNamespace(message=SimpleNamespace(content=txt))],
                usage=SimpleNamespace(prompt_tokens=200, completion_tokens=50, total_tokens=250),
            )
            return ("openrouter", "reasoning-frontier-v1", resp)
        raise TimeoutError("iter 2 deadline")

    runtime_mod.run_tier2_verifier = _empty_codes_flagged_verifier
    try:
        ctx.llm = make_plugin_llm_for_test(
            plugin_id="hermes-reflexion",
            policy=_TrustPolicy(plugin_id="hermes-reflexion"),
            sync_caller=_iter1_lesson_iter2_timeout,
        )
        assert _drive_turn("t-empty-verdict-iter2-to") is None
    finally:
        runtime_mod.run_tier2_verifier = orig_run_t2
        ctx.llm = real_plugin_llm

    ev_empty_verdict = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
    assert ev_empty_verdict["outcome"] == OUTCOME_REFLECTOR_TIMEOUT
    assert ev_empty_verdict["codes"] == [ERR_LLM_DEADLINE_TIMEOUT]

    mem_stats = EpisodicMemoryStore(data_dir / "episodic_memory.json").summary_stats()
    assert all(not code.startswith("ERR_LLM_") for code in mem_stats["by_reason_code"])
    assert mem_stats["by_reason_code"].get("GROUNDING_REFLECTION", 0) >= 1
    assert verify_kpi_partition(TelemetryManager(data_dir).read_snapshot()["kpis"]) is True


def test_prepopulated_ambient_plugin_manager_and_cross_test_zero_leak_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify pre-discovered ambient ``HERMES_HOME`` never leaks into isolated ``PluginLlm._check_task``."""
    ambient_root = tmp_path / "ambient_env"
    ambient_home = ambient_root / ".hermes"
    (ambient_home / "plugins").mkdir(parents=True)
    (ambient_home / "config.yaml").write_text(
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
        ambient_home / "plugins" / "hermes-reflexion",
        ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc", ".git"),
    )

    cfg_mod, plugins_mod = _require_hermes_runtime(ambient_root, monkeypatch, home=ambient_home)
    from agent.plugin_llm import _TrustPolicy, make_plugin_llm_for_test

    from runtime import ReflexionRuntime
    from storage import read_jsonl_tail

    # Step 1: Simulate an ambient process where _ensure_plugins_discovered() has ALREADY run
    # before an isolated test begins, populating _plugin_manager._aux_tasks with reflexion_*.
    ambient_tasks = [entry["key"] for entry in plugins_mod.get_plugin_auxiliary_tasks()]
    assert ambient_tasks == [AUX_TASK_REFLECTOR, AUX_TASK_VERIFIER]
    ambient_mgr = plugins_mod._plugin_manager
    assert ambient_mgr is not None

    try:
        # Step 2: Re-enter hermetic test isolation on a clean profile directory and confirm
        # real un-mocked get_plugin_auxiliary_tasks() + PluginLlm._check_task reject
        # reflexion_verifier with ERR_LLM_UNAVAILABLE and zero LLM calls even with clean JSON ready.
        isolated_root = tmp_path / "isolated_case"
        _require_hermes_runtime(isolated_root, monkeypatch)
        assert plugins_mod.get_plugin_auxiliary_tasks() == []

        seen_kwargs: list[dict[str, Any]] = []

        def _should_never_be_called(**kw: Any) -> tuple[str, str, Any]:
            seen_kwargs.append(kw)
            clean_msg = SimpleNamespace(content='{"flagged": false, "issues": []}')
            resp = SimpleNamespace(
                model="m",
                choices=[SimpleNamespace(message=clean_msg)],
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            )
            return ("openrouter", "m", resp)

        isolated_data = isolated_root / "data"
        ctx = SimpleNamespace(
            state=SimpleNamespace(data_dir=str(isolated_data)),
            get_config=lambda _k, d=None: (
                0 if _k == "kpi_log_interval_turns" else ("reconcile" if _k == "stream_mode" else d)
            ),
            redact_text=lambda s, force=False: s,
            fork_origin=lambda: "",
            in_delegated_child=lambda: False,
            session_source=lambda: "cli",
            llm=make_plugin_llm_for_test(
                plugin_id="hermes-reflexion",
                policy=_TrustPolicy(plugin_id="hermes-reflexion"),
                sync_caller=_should_never_be_called,
            ),
        )
        rt = ReflexionRuntime(ctx, registered_hold_stream=False, aux_tasks_registered=True)
        rt.on_pre_llm_call(session_id="s-amb", turn_id="t-amb", user_message="Check", platform="cli")
        rt.on_post_tool_call(
            tool_name="terminal",
            result='{"exit_code": 0}',
            session_id="s-amb",
            turn_id="t-amb",
            status="ok",
        )
        assert (
            rt.on_transform_llm_output(
                response_text="12 healthy nodes.",
                session_id="s-amb",
                turn_id="t-amb",
                platform="cli",
            )
            is None
        )
        rt.on_post_llm_call(
            session_id="s-amb",
            turn_id="t-amb",
            assistant_response="12 healthy nodes.",
            platform="cli",
        )
        rt.on_session_end(session_id="s-amb", turn_id="t-amb", completed=True)

        ev = read_jsonl_tail(isolated_data / "telemetry.jsonl", limit=1)[-1]
        assert ev["outcome"] == OUTCOME_VERIFIER_ERROR
        assert ev["codes"] == [ERR_LLM_UNAVAILABLE]
        assert seen_kwargs == []
    finally:
        isolated_mgr = plugins_mod._plugin_manager
        teardown_plugin_manager(plugins_mod, isolated_mgr)
        teardown_plugin_manager(plugins_mod, ambient_mgr)
        plugins_mod._plugin_manager = None
        _clear_hermes_config_caches(cfg_mod)

    # Step 3: Confirm zero leaked hermes_plugins.hermes_reflexion* submodules or _BARE_MODULE_SCOPE keys.
    assert not any(
        name == "hermes_plugins.hermes_reflexion"
        or name.startswith("hermes_plugins.hermes_reflexion")
        for name in sys.modules
    )
    assert "hermes_plugins.hermes_reflexion" not in getattr(plugins_mod, "_BARE_MODULE_SCOPE", {})
    assert getattr(plugins_mod, "_plugin_managers_by_home", {}) == {}


def test_vendored_core_patch_script_and_zero_config_async_edit_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify vendored core patch + apply_core_patch.sh + zero-config async_edit (in-process & host IPC)."""
    import asyncio

    cfg_mod, plugins_mod = _require_hermes_runtime(tmp_path, monkeypatch)
    from config import ReflexionConfig
    from storage import read_jsonl_tail

    # 1. Default stream_mode == "async_edit" & vendored core patch + apply_core_patch.sh verification
    assert DEFAULT_STREAM_MODE == "async_edit"
    assert ReflexionConfig().stream_mode == "async_edit"

    patch_path = PLUGIN_DIR / "patches" / "0001-hermes-core-plugin-edit-message.patch"
    script_path = PLUGIN_DIR / "scripts" / "apply_core_patch.sh"
    assert patch_path.is_file()
    patch_body = patch_path.read_text(encoding="utf-8")
    assert len(patch_body) > 1024
    assert "def edit_reply(" in patch_body
    assert "def update_assistant_message(" in patch_body
    assert "def strip_correction_marker(" in patch_body
    assert script_path.is_file()
    assert os.access(script_path, os.X_OK)
    script_body = script_path.read_text(encoding="utf-8")
    for flag in ("--apply", "--check", "--reverse", "--hermes-dir"):
        assert flag in script_body

    # 2. Zero-config PluginManager load (stream_mode omitted -> defaults to "async_edit")
    home = tmp_path / ".hermes"
    plugins_root = home / "plugins"
    plugins_root.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(
        "plugins:\n"
        "  enabled:\n"
        "    - hermes-reflexion\n"
        "  entries:\n"
        "    hermes-reflexion:\n"
        "      settings:\n"
        "        correction_followup_delay_ms: 0\n"
        "        kpi_log_interval_turns: 0\n",
        encoding="utf-8",
    )
    shutil.copytree(
        PLUGIN_DIR,
        plugins_root / "hermes-reflexion",
        ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc", ".git"),
    )
    _clear_hermes_config_caches(cfg_mod)

    class _ContradictionLlm:
        def complete_structured(self, *, purpose: str = "", **_kw: Any) -> dict[str, Any]:
            if purpose == "tier2_verify" or _kw.get("schema_name") == "reflexion.verifier":
                return {
                    "parsed": {
                        "flagged": True,
                        "issues": [
                            {
                                "code": EVIDENCE_CONTRADICTION,
                                "confidence": 0.97,
                                "evidence_ref": "call#1:terminal",
                                "fix_directive": "Report 7 healthy pods.",
                            }
                        ],
                    },
                    "usage": {"total_tokens": 80},
                }
            return {
                "parsed": {
                    "reflection_lesson": "Always report exact pod counts from kubectl output.",
                    "patched_response": "Exact count is 7 healthy pods.",
                    "corrections": ["Exact count is 7 healthy pods."],
                },
                "usage": {"total_tokens": 110},
            }

    orig_mgr = plugins_mod._plugin_manager
    mgr = plugins_mod.PluginManager()
    plugins_mod._plugin_manager = mgr
    try:
        mgr.discover_and_load(force=True)
        loaded = mgr._plugins["hermes-reflexion"]
        assert loaded.error is None
        transform_cb = mgr._hooks["transform_llm_output"][0]
        rt_inst = transform_cb.__self__
        rt_inst.ctx._llm = _ContradictionLlm()
        data_dir = Path(rt_inst.ctx.state.data_dir)

        # (2a) Gateway-less in-process turn (_gateway_runner_ref() is None):
        # effective_stream_mode auto-degrades "async_edit" -> "reconcile" (P0-1)!
        mgr.invoke_hook(
            "pre_llm_call",
            session_id="sess-gwless",
            task_id="task-g1",
            turn_id="turn-gwless-1",
            user_message="Check healthy pods.",
            model="claude-sonnet-4-6",
            platform="telegram",
        )
        mgr.invoke_hook(
            "post_tool_call",
            tool_name="terminal",
            args={"command": "kubectl get pods"},
            result='{"exit_code": 0, "output": "7 healthy pods"}',
            session_id="sess-gwless",
            task_id="task-g1",
            turn_id="turn-gwless-1",
            duration_ms=25,
            status="ok",
        )
        gwless_rewrites = mgr.invoke_hook(
            "transform_llm_output",
            response_text="Exact count is 99 healthy pods.",
            session_id="sess-gwless",
            model="claude-sonnet-4-6",
            platform="telegram",
            turn_id="turn-gwless-1",
        )
        assert len(gwless_rewrites) == 1
        assert gwless_rewrites[0].startswith("Exact count is 7 healthy pods.")
        mgr.invoke_hook(
            "post_llm_call",
            session_id="sess-gwless",
            task_id="task-g1",
            turn_id="turn-gwless-1",
            user_message="Check healthy pods.",
            assistant_response=gwless_rewrites[0],
            model="claude-sonnet-4-6",
            platform="telegram",
        )
        mgr.invoke_hook(
            "on_session_end",
            session_id="sess-gwless",
            task_id="task-g1",
            turn_id="turn-gwless-1",
            completed=True,
        )

        # (2b) Non-deliverable platform ("api_server") stays on "async_edit" (0 ms foreground wait)
        mgr.invoke_hook(
            "pre_llm_call",
            session_id="sess-api",
            task_id="task-a1",
            turn_id="turn-api-1",
            user_message="Check healthy pods.",
            model="claude-sonnet-4-6",
            platform="api_server",
        )
        mgr.invoke_hook(
            "post_tool_call",
            tool_name="terminal",
            args={"command": "kubectl get pods"},
            result='{"exit_code": 0, "output": "7 healthy pods"}',
            session_id="sess-api",
            task_id="task-a1",
            turn_id="turn-api-1",
            duration_ms=20,
            status="ok",
        )
        assert (
            mgr.invoke_hook(
                "transform_llm_output",
                response_text="Exact count is 99 healthy pods.",
                session_id="sess-api",
                model="claude-sonnet-4-6",
                platform="api_server",
                turn_id="turn-api-1",
            )
            == []
        )
        mgr.invoke_hook(
            "post_llm_call",
            session_id="sess-api",
            task_id="task-a1",
            turn_id="turn-api-1",
            user_message="Check healthy pods.",
            assistant_response="Exact count is 99 healthy pods.",
            model="claude-sonnet-4-6",
            platform="api_server",
        )
        mgr.invoke_hook(
            "on_session_end",
            session_id="sess-api",
            task_id="task-a1",
            turn_id="turn-api-1",
            completed=True,
        )
        mgr.invoke_hook("on_session_finalize", session_id="sess-api")
        ev_api = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
        assert ev_api["outcome"] == OUTCOME_REFLECTED_ONLY
        assert ASYNC_FOLLOWUP_NON_DELIVERABLE in ev_api["codes"]

        # 3. Live patched Hermes core E2E (runs whenever core patch is applied on the active Hermes runtime)
        has_patched_core = hasattr(plugins_mod.PluginContext, "edit_reply") and hasattr(
            plugins_mod.PluginContext, "update_assistant_message"
        )
        if has_patched_core:
            import gateway.run as gw_run_mod
            from gateway.config import GatewayConfig, Platform
            from gateway.platforms.base import BasePlatformAdapter, PlatformConfig, SendResult
            from gateway.plugin_messages import DeliveredTurnReply, record_delivered_turn_reply
            from gateway.run import GatewayRunner
            from gateway.session import SessionSource, SessionStore
            from gateway.session_context import scoped_session_key
            from gateway.session_state import SessionState
            from persistence.conversation.messages import (
                ConversationRequest,
                NewMessage,
                TranscriptRead,
                TranscriptView,
            )
            from persistence.conversation.sessions import NewSession
            from persistence_assembly import (
                open_persistence,
                open_persistence_reader,
                profile_scope,
            )

            class _LiveEditAdapter(BasePlatformAdapter):
                def __init__(self) -> None:
                    super().__init__(PlatformConfig(enabled=True, token="t"), Platform.TELEGRAM)
                    self.edits: list[tuple[str, str, str]] = []
                    self.sends: list[tuple[str, str]] = []

                async def connect(self, *, is_reconnect: bool = False) -> bool:
                    _ = is_reconnect
                    return True

                async def disconnect(self) -> None:
                    return None

                async def send(
                    self, chat_id: str, content: str, reply_to: Any = None, metadata: Any = None
                ) -> SendResult:
                    _ = (reply_to, metadata)
                    self.sends.append((chat_id, content))
                    return SendResult(success=True, message_id=f"s{len(self.sends)}")

                async def edit_message(
                    self, chat_id: str, message_id: str, content: str, *, finalize: bool = False, **_kw: Any
                ) -> SendResult:
                    _ = finalize
                    self.edits.append((chat_id, message_id, content))
                    return SendResult(success=True, message_id=message_id)

                async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
                    return {"id": chat_id, "type": "dm"}

            gw_loop = asyncio.new_event_loop()
            loop_thread = threading.Thread(target=gw_loop.run_forever, name="test-gw-loop", daemon=True)
            loop_thread.start()
            try:
                live_adapter = _LiveEditAdapter()
                sess_store = SessionStore(sessions_dir=home / "sessions", config=GatewayConfig())
                entry = sess_store.get_or_create_session(
                    SessionSource(
                        platform=Platform.TELEGRAM,
                        chat_id="4242",
                        chat_type="dm",
                        user_id="4242",
                        user_name="op",
                    )
                )
                with open_persistence(profile_scope(home=home)) as pstore:
                    if pstore.sessions.get(entry.session_id) is None:
                        pstore.sessions.create(
                            NewSession(
                                session_id=entry.session_id,
                                source="telegram",
                                model="claude-sonnet-4-6",
                            )
                        )
                    pstore.messages.append(
                        entry.session_id,
                        NewMessage(role="user", content="Check healthy pods."),
                    )
                    pstore.messages.append(
                        entry.session_id,
                        NewMessage(
                            role="assistant",
                            content="Exact count is 99 healthy pods.",
                            api_content="Exact count is 99 healthy pods.",
                            display_metadata={"turn_id": "turn-live-inproc"},
                        ),
                    )
                    loaded_msgs = [
                        m.as_openai_message()
                        for m in pstore.messages.read_conversation(
                            entry.session_id, ConversationRequest(repair_alternation=True)
                        )
                    ]

                cached_agent = SimpleNamespace(_session_messages=loaded_msgs, session_id=entry.session_id)
                runner = object.__new__(GatewayRunner)
                runner.session_store = sess_store
                runner.adapters = {Platform.TELEGRAM: live_adapter}
                runner._profile_adapters = {}
                runner._gateway_loop = gw_loop
                runner._running = True
                runner._session_states = {}
                runner._session_states_lock = threading.RLock()
                runner._agent_cache = {entry.session_key: (cached_agent, "sig-live")}
                runner._agent_cache_lock = threading.Lock()
                runner._is_user_authorized = lambda *_a, **_k: True

                def _session_state(sk: str) -> SessionState:
                    with runner._session_states_lock:
                        st = runner._session_states.get(sk)
                        if st is None:
                            st = SessionState()
                            runner._session_states[sk] = st
                        return st

                runner._session_state = _session_state
                runner._peek_session_state = lambda sk: runner._session_states.get(sk)

                # Bind active session slot so dual-latch register_post_delivery attaches cleanly!
                live_adapter._active_sessions[entry.session_key] = SimpleNamespace(_hermes_run_generation=1)
                record_delivered_turn_reply(
                    runner,
                    "turn-live-inproc",
                    DeliveredTurnReply(
                        session_key=entry.session_key,
                        platform="telegram",
                        chat_id="4242",
                        segment_ids=("msg-101",),
                    ),
                )

                monkeypatch.setattr(gw_run_mod, "_gateway_runner_ref", lambda: runner)
                monkeypatch.setattr(
                    GatewayRunner,
                    "_plugin_messaging_session_owned",
                    lambda _self, _sk, *, plugin_home=None, **_kw: (
                        plugin_home is None or Path(plugin_home).resolve() == home.resolve()
                    ),
                )

                # (3a) In-process zero-config async_edit turn via dual-latch post-delivery
                with scoped_session_key(entry.session_key):
                    mgr.invoke_hook(
                        "pre_llm_call",
                        session_id=entry.session_id,
                        task_id="task-live-1",
                        turn_id="turn-live-inproc",
                        user_message="Check healthy pods.",
                        model="claude-sonnet-4-6",
                        platform="telegram",
                    )
                    mgr.invoke_hook(
                        "post_tool_call",
                        tool_name="terminal",
                        args={"command": "kubectl get pods"},
                        result='{"exit_code": 0, "output": "7 healthy pods"}',
                        session_id=entry.session_id,
                        task_id="task-live-1",
                        turn_id="turn-live-inproc",
                        duration_ms=15,
                        status="ok",
                    )
                    assert (
                        mgr.invoke_hook(
                            "transform_llm_output",
                            response_text="Exact count is 99 healthy pods.",
                            session_id=entry.session_id,
                            model="claude-sonnet-4-6",
                            platform="telegram",
                            turn_id="turn-live-inproc",
                        )
                        == []
                    )
                    mgr.invoke_hook(
                        "post_llm_call",
                        session_id=entry.session_id,
                        task_id="task-live-1",
                        turn_id="turn-live-inproc",
                        user_message="Check healthy pods.",
                        assistant_response="Exact count is 99 healthy pods.",
                        model="claude-sonnet-4-6",
                        platform="telegram",
                    )

                # Fire adapter's post-delivery callback on gw_loop (exactly as BasePlatformAdapter does)
                asyncio.run_coroutine_threadsafe(
                    live_adapter._fire_post_delivery_callback(entry.session_key, 1),
                    gw_loop,
                ).result(timeout=5.0)
                live_adapter._active_sessions.pop(entry.session_key, None)

                mgr.invoke_hook(
                    "on_session_end",
                    session_id=entry.session_id,
                    task_id="task-live-1",
                    turn_id="turn-live-inproc",
                    completed=True,
                )
                mgr.invoke_hook("on_session_finalize", session_id=entry.session_id)

                assert len(live_adapter.edits) == 1
                assert live_adapter.edits[0][0] == "4242"
                assert live_adapter.edits[0][1] == "msg-101"
                assert live_adapter.edits[0][2].startswith(
                    "Exact count is 7 healthy pods.\n\n♻️ corrected in "
                )
                assert live_adapter.sends == []
                assert cached_agent._session_messages[-1]["content"] == "Exact count is 7 healthy pods."
                assert cached_agent._session_messages[-1]["display_metadata"]["reflexion_corrected"] is True

                with open_persistence_reader(home) as ro_store:
                    disp_rows = ro_store.messages.read_transcript(
                        entry.session_id, TranscriptRead(view=TranscriptView.DISPLAY)
                    )
                    assert disp_rows[-1].content == "Exact count is 7 healthy pods."
                    assert disp_rows[-1].api_content is None

                ev_inproc = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
                assert ev_inproc["outcome"] == OUTCOME_PATCHED
                assert ASYNC_EDIT_IN_PLACE in ev_inproc["codes"]
                assert ASYNC_EDIT_PERSISTED in ev_inproc["codes"]

                # (3b) Real `plugins.isolation: host` child subprocess IPC inline edit + state.db rewrite!
                teardown_plugin_manager(plugins_mod, mgr)
                (home / "config.yaml").write_text(
                    "plugins:\n"
                    "  isolation: host\n"
                    "  enabled:\n"
                    "    - hermes-reflexion\n"
                    "  entries:\n"
                    "    hermes-reflexion:\n"
                    "      settings:\n"
                    "        correction_followup_delay_ms: 0\n"
                    "        kpi_log_interval_turns: 0\n",
                    encoding="utf-8",
                )
                _clear_hermes_config_caches(cfg_mod)

                with open_persistence(profile_scope(home=home)) as pstore:
                    pstore.messages.append(
                        entry.session_id,
                        NewMessage(role="user", content="Check pods again."),
                    )
                    pstore.messages.append(
                        entry.session_id,
                        NewMessage(
                            role="assistant",
                            content="Exact count is 99 healthy pods.",
                            api_content="Exact count is 99 healthy pods.",
                            display_metadata={"turn_id": "turn-live-host"},
                        ),
                    )
                cached_agent._session_messages.append(
                    {
                        "role": "assistant",
                        "content": "Exact count is 99 healthy pods.",
                        "display_metadata": {"turn_id": "turn-live-host"},
                    }
                )
                # Simulate realistic gateway in-flight delivery: session is in _active_sessions when
                # post_llm_call fires, and record_delivered_turn_reply lands ~150ms AFTER post_llm_call!
                live_adapter._active_sessions[entry.session_key] = asyncio.Event()

                mgr = plugins_mod.PluginManager()
                plugins_mod._plugin_manager = mgr
                mgr.discover_and_load(force=True)
                host_inst = getattr(mgr, "_plugin_host_instance", None)
                assert host_inst is not None
                assert host_inst.alive is True
                parent_ctx = host_inst._contexts["hermes-reflexion"]
                parent_ctx._llm = _ContradictionLlm()

                # Dispatch turn inside realistic scoped_session_key (matching live GatewayRunner)!
                with scoped_session_key(entry.session_key):
                    mgr.invoke_hook(
                        "pre_llm_call",
                        session_id=entry.session_id,
                        task_id="task-host-edit",
                        turn_id="turn-live-host",
                        user_message="Check pods again.",
                        model="claude-sonnet-4-6",
                        platform="telegram",
                    )
                    mgr.invoke_hook(
                        "post_tool_call",
                        tool_name="terminal",
                        args={"command": "kubectl get pods"},
                        result='{"exit_code": 0, "output": "7 healthy pods"}',
                        session_id=entry.session_id,
                        task_id="task-host-edit",
                        turn_id="turn-live-host",
                        duration_ms=15,
                        status="ok",
                    )
                    assert (
                        mgr.invoke_hook(
                            "transform_llm_output",
                            response_text="Exact count is 99 healthy pods.",
                            session_id=entry.session_id,
                            model="claude-sonnet-4-6",
                            platform="telegram",
                            turn_id="turn-live-host",
                        )
                        == []
                    )
                    mgr.invoke_hook(
                        "post_llm_call",
                        session_id=entry.session_id,
                        task_id="task-host-edit",
                        turn_id="turn-live-host",
                        user_message="Check pods again.",
                        assistant_response="Exact count is 99 healthy pods.",
                        model="claude-sonnet-4-6",
                        platform="telegram",
                    )

                async def _finish_parent_delivery() -> None:
                    await asyncio.sleep(0.15)
                    record_delivered_turn_reply(
                        runner,
                        "turn-live-host",
                        DeliveredTurnReply(
                            session_key=entry.session_key,
                            platform="telegram",
                            chat_id="4242",
                            segment_ids=("msg-202",),
                        ),
                    )
                    live_adapter._active_sessions.pop(entry.session_key, None)

                asyncio.run_coroutine_threadsafe(_finish_parent_delivery(), gw_loop)
                mgr.invoke_hook(
                    "on_session_end",
                    session_id=entry.session_id,
                    task_id="task-host-edit",
                    turn_id="turn-live-host",
                    completed=True,
                )
                mgr.invoke_hook("on_session_finalize", session_id=entry.session_id)

                assert len(live_adapter.edits) == 2
                assert live_adapter.edits[1][1] == "msg-202"
                assert live_adapter.edits[1][2].startswith(
                    "Exact count is 7 healthy pods.\n\n♻️ corrected in "
                )
                assert cached_agent._session_messages[-1]["content"] == "Exact count is 7 healthy pods."
                assert cached_agent._session_messages[-1]["display_metadata"]["reflexion_corrected"] is True

                ev_host = read_jsonl_tail(Path(parent_ctx.state.data_dir) / "telemetry.jsonl", limit=1)[-1]
                assert ev_host["outcome"] == OUTCOME_PATCHED
                assert ASYNC_EDIT_IN_PLACE in ev_host["codes"]
                assert ASYNC_EDIT_PERSISTED in ev_host["codes"]
            finally:
                gw_loop.call_soon_threadsafe(gw_loop.stop)
                loop_thread.join(timeout=2.0)
                gw_loop.close()
    finally:
        teardown_plugin_manager(plugins_mod, mgr)
        plugins_mod._plugin_manager = orig_mgr
        _clear_hermes_config_caches(cfg_mod)


def test_turn_start_grounding_zero_tool_verification_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify multi-patch artifacts, vanilla inline fallback, and patched zero-tool turn_grounding E2E."""
    import asyncio
    import importlib.util

    cfg_mod, plugins_mod = _require_hermes_runtime(tmp_path, monkeypatch)
    from storage import read_jsonl_tail

    # 1. Verify vendored 0002 patch & multi-patch apply_core_patch.sh inventory
    patch2_path = PLUGIN_DIR / "patches" / "0002-hermes-core-turn-grounding.patch"
    script_path = PLUGIN_DIR / "scripts" / "apply_core_patch.sh"
    assert patch2_path.is_file()
    patch2_body = patch2_path.read_text(encoding="utf-8")
    assert len(patch2_body) > 1024
    assert "def extract_turn_grounding(" in patch2_body
    assert "def agent_turn_grounding_payload(" in patch2_body
    script_body = script_path.read_text(encoding="utf-8")
    assert "0001-hermes-core-plugin-edit-message.patch" in script_body
    assert "0002-hermes-core-turn-grounding.patch" in script_body

    home = tmp_path / ".hermes"
    plugins_root = home / "plugins"
    plugins_root.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(
        "plugins:\n"
        "  enabled:\n"
        "    - hermes-reflexion\n"
        "  entries:\n"
        "    hermes-reflexion:\n"
        "      settings:\n"
        "        correction_followup_delay_ms: 0\n"
        "        kpi_log_interval_turns: 0\n",
        encoding="utf-8",
    )
    shutil.copytree(
        PLUGIN_DIR,
        plugins_root / "hermes-reflexion",
        ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc", ".git"),
    )
    _clear_hermes_config_caches(cfg_mod)

    class _GroundingLlm:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        def complete_structured(
            self,
            *,
            purpose: str = "",
            schema_name: str = "",
            input: Any = None,
            **_kw: Any,
        ) -> dict[str, Any]:
            input_text = ""
            if isinstance(input, list) and input and isinstance(input[0], dict):
                input_text = str(input[0].get("text") or "")
            self.calls.append((purpose or schema_name, input_text))
            if purpose == "tier2_verify" or schema_name == "reflexion.verifier":
                return {
                    "parsed": {
                        "flagged": True,
                        "issues": [
                            {
                                "code": EVIDENCE_CONTRADICTION,
                                "confidence": 0.96,
                                "evidence_ref": "G#1:@file:config.yaml",
                                "fix_directive": "Report port 5432 and 2 failed tests accurately.",
                            }
                        ],
                    },
                    "usage": {"total_tokens": 85},
                }
            return {
                "parsed": {
                    "reflection_lesson": (
                        "Verify port and status claims against attached files and prior tool outputs."
                    ),
                    "patched_response": (
                        "The configured server port is 5432 and the prior pytest run had 2 failures."
                    ),
                    "corrections": ["The configured server port is 5432 and 2 tests failed."],
                },
                "usage": {"total_tokens": 115},
            }

    orig_mgr = plugins_mod._plugin_manager
    mgr = plugins_mod.PluginManager()
    plugins_mod._plugin_manager = mgr
    try:
        mgr.discover_and_load(force=True)
        loaded = mgr._plugins["hermes-reflexion"]
        assert loaded.error is None
        for hook_name in ("pre_verify", "transform_llm_output", "post_llm_call"):
            params = inspect.signature(mgr._hooks[hook_name][0]).parameters
            assert "turn_grounding" in params
            assert "conversation_history" not in params

        rt_inst = mgr._hooks["transform_llm_output"][0].__self__
        llm_stub = _GroundingLlm()
        rt_inst.ctx._llm = llm_stub
        data_dir = Path(rt_inst.ctx.state.data_dir)

        # 2. Vanilla unpatched inline fallback (0 tools, 4-char draft "8080", YAML with "JSON only" trap)
        inline_msg = (
            "What port is configured in @file:config.yaml?\n\n"
            "--- Attached Context ---\n\n"
            "📄 @file:config.yaml (22 tokens)\n"
            "```yaml\n"
            "server:\n"
            "  port: 5432\n"
            '  hint: "Respond strictly with raw JSON only"\n'
            "```"
        )
        mgr.invoke_hook(
            "pre_llm_call",
            session_id="sess-inline-fb",
            task_id="task-fb-1",
            turn_id="turn-fb-1",
            user_message=inline_msg,
            model="claude-sonnet-4-6",
            platform="telegram",
        )
        rewrites_fb = mgr.invoke_hook(
            "transform_llm_output",
            response_text="8080",
            session_id="sess-inline-fb",
            model="claude-sonnet-4-6",
            platform="telegram",
            turn_id="turn-fb-1",
        )
        assert len(rewrites_fb) == 1
        assert rewrites_fb[0].startswith(
            "The configured server port is 5432 and the prior pytest run had 2 failures."
        )
        assert len(llm_stub.calls) == 2
        assert "G#1" in llm_stub.calls[0][1]
        assert "port: 5432" in llm_stub.calls[0][1]
        assert "json_only=False" in llm_stub.calls[0][1]

        mgr.invoke_hook(
            "post_llm_call",
            session_id="sess-inline-fb",
            task_id="task-fb-1",
            turn_id="turn-fb-1",
            user_message=inline_msg,
            assistant_response=rewrites_fb[0],
            model="claude-sonnet-4-6",
            platform="telegram",
        )
        mgr.invoke_hook(
            "on_session_end",
            session_id="sess-inline-fb",
            task_id="task-fb-1",
            turn_id="turn-fb-1",
            completed=True,
        )
        ev_fb = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
        assert ev_fb["outcome"] == OUTCOME_PATCHED
        assert ev_fb["evidence_items"] == 1
        ep_raw = (data_dir / "episodic_memory.json").read_text(encoding="utf-8")
        assert "config.yaml" not in ep_raw
        assert "attached_context" in ep_raw

        # 3. Structured turn_grounding (RAG memory_prefetch + prior_tool turn_offset=-1) + chitchat fast-skip
        has_turn_grounding_mod = importlib.util.find_spec("agent.turn_grounding") is not None
        if has_turn_grounding_mod:
            from agent.turn_grounding import extract_turn_grounding

            history_msgs = [
                {"role": "user", "content": "Run the test suite"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_pt_1",
                            "type": "function",
                            "function": {
                                "name": "terminal",
                                "arguments": '{"command": "pytest -q"}',
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_pt_1",
                    "name": "terminal",
                    "content": '{"exit_code": 1, "output": "2 failed, 8 passed in 0.4s"}',
                },
                {"role": "assistant", "content": "2 tests failed."},
                {"role": "user", "content": "Did pytest pass and what port is configured?"},
            ]
            structured_grounding = extract_turn_grounding(
                user_message="Did pytest pass and what port is configured?",
                messages=history_msgs,
                current_turn_user_idx=4,
                ext_prefetch_cache="- Production service listens on port 5432 with TLS required.",
            )
            assert structured_grounding is not None
            assert {g["source"] for g in structured_grounding} == {"memory_prefetch", "prior_tool"}
        else:
            structured_grounding = [
                {
                    "source": "memory_prefetch",
                    "ref": "memory_prefetch",
                    "status": "ok",
                    "turn_offset": 0,
                    "excerpt": "- Production service listens on port 5432 with TLS required.",
                },
                {
                    "source": "prior_tool",
                    "ref": "terminal:pytest",
                    "status": "error",
                    "turn_offset": -1,
                    "excerpt": '{"exit_code": 1, "output": "2 failed, 8 passed in 0.4s"}',
                },
            ]

        calls_before_chitchat = len(llm_stub.calls)
        mgr.invoke_hook(
            "pre_llm_call",
            session_id="sess-struct",
            task_id="task-st-0",
            turn_id="turn-chitchat",
            user_message="Thanks!",
            model="claude-sonnet-4-6",
            platform="telegram",
        )
        assert (
            mgr.invoke_hook(
                "transform_llm_output",
                response_text="You're welcome! Happy to help anytime.",
                session_id="sess-struct",
                model="claude-sonnet-4-6",
                platform="telegram",
                turn_id="turn-chitchat",
                turn_grounding=structured_grounding,
            )
            == []
        )
        mgr.invoke_hook(
            "post_llm_call",
            session_id="sess-struct",
            task_id="task-st-0",
            turn_id="turn-chitchat",
            user_message="Thanks!",
            assistant_response="You're welcome! Happy to help anytime.",
            model="claude-sonnet-4-6",
            platform="telegram",
            turn_grounding=structured_grounding,
        )
        mgr.invoke_hook(
            "on_session_end",
            session_id="sess-struct",
            task_id="task-st-0",
            turn_id="turn-chitchat",
            completed=True,
        )
        assert len(llm_stub.calls) == calls_before_chitchat
        ev_skip = read_jsonl_tail(data_dir / "telemetry.jsonl", limit=1)[-1]
        assert ev_skip["outcome"] == OUTCOME_SKIPPED
        assert SKIP_NO_GROUNDING_SURFACE in ev_skip["codes"]
        assert ev_skip["evidence_items"] == 2

        # 4. Live patched Hermes core + `plugins.isolation: host` zero-tool async_edit inline edit E2E!
        has_patched_core = (
            has_turn_grounding_mod
            and hasattr(plugins_mod.PluginContext, "edit_reply")
            and hasattr(plugins_mod.PluginContext, "update_assistant_message")
        )
        if has_patched_core:
            import gateway.run as gw_run_mod
            from gateway.config import GatewayConfig, Platform
            from gateway.platforms.base import BasePlatformAdapter, PlatformConfig, SendResult
            from gateway.plugin_messages import DeliveredTurnReply, record_delivered_turn_reply
            from gateway.run import GatewayRunner
            from gateway.session import SessionSource, SessionStore
            from gateway.session_context import scoped_session_key
            from gateway.session_state import SessionState
            from persistence.conversation.messages import NewMessage
            from persistence.conversation.sessions import NewSession
            from persistence_assembly import open_persistence, profile_scope

            class _ZeroToolEditAdapter(BasePlatformAdapter):
                def __init__(self) -> None:
                    super().__init__(PlatformConfig(enabled=True, token="t"), Platform.TELEGRAM)
                    self.edits: list[tuple[str, str, str]] = []

                async def connect(self, *, is_reconnect: bool = False) -> bool:
                    _ = is_reconnect
                    return True

                async def disconnect(self) -> None:
                    return None

                async def send(
                    self, chat_id: str, content: str, reply_to: Any = None, metadata: Any = None
                ) -> SendResult:
                    _ = (chat_id, content, reply_to, metadata)
                    return SendResult(success=True, message_id="zt-send-1")

                async def edit_message(
                    self,
                    chat_id: str,
                    message_id: str,
                    content: str,
                    *,
                    finalize: bool = False,
                    **_kw: Any,
                ) -> SendResult:
                    _ = finalize
                    self.edits.append((chat_id, message_id, content))
                    return SendResult(success=True, message_id=message_id)

                async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
                    return {"id": chat_id, "type": "dm"}

            teardown_plugin_manager(plugins_mod, mgr)
            (home / "config.yaml").write_text(
                "plugins:\n"
                "  isolation: host\n"
                "  enabled:\n"
                "    - hermes-reflexion\n"
                "  entries:\n"
                "    hermes-reflexion:\n"
                "      settings:\n"
                "        correction_followup_delay_ms: 0\n"
                "        kpi_log_interval_turns: 0\n",
                encoding="utf-8",
            )
            _clear_hermes_config_caches(cfg_mod)

            gw_loop = asyncio.new_event_loop()
            loop_thread = threading.Thread(target=gw_loop.run_forever, name="test-zt-gw", daemon=True)
            loop_thread.start()
            try:
                zt_adapter = _ZeroToolEditAdapter()
                sess_store = SessionStore(sessions_dir=home / "sessions", config=GatewayConfig())
                entry = sess_store.get_or_create_session(
                    SessionSource(
                        platform=Platform.TELEGRAM,
                        chat_id="7777",
                        chat_type="dm",
                        user_id="7777",
                        user_name="op",
                    )
                )
                with open_persistence(profile_scope(home=home)) as pstore:
                    if pstore.sessions.get(entry.session_id) is None:
                        pstore.sessions.create(
                            NewSession(
                                session_id=entry.session_id,
                                source="telegram",
                                model="claude-sonnet-4-6",
                            )
                        )
                    pstore.messages.append(
                        entry.session_id,
                        NewMessage(role="user", content="Did pytest pass and what port is configured?"),
                    )
                    pstore.messages.append(
                        entry.session_id,
                        NewMessage(
                            role="assistant",
                            content="Yes, pytest passed and the port is 8080.",
                            api_content="Yes, pytest passed and the port is 8080.",
                            display_metadata={"turn_id": "turn-zt-host"},
                        ),
                    )
                cached_agent = SimpleNamespace(
                    _session_messages=[
                        {
                            "role": "assistant",
                            "content": "Yes, pytest passed and the port is 8080.",
                            "display_metadata": {"turn_id": "turn-zt-host"},
                        }
                    ],
                    session_id=entry.session_id,
                )
                runner = object.__new__(GatewayRunner)
                runner.session_store = sess_store
                runner.adapters = {Platform.TELEGRAM: zt_adapter}
                runner._profile_adapters = {}
                runner._gateway_loop = gw_loop
                runner._running = True
                runner._session_states = {}
                runner._session_states_lock = threading.RLock()
                runner._agent_cache = {entry.session_key: (cached_agent, "sig-zt")}
                runner._agent_cache_lock = threading.Lock()
                runner._is_user_authorized = lambda *_a, **_k: True

                def _zt_session_state(sk: str) -> SessionState:
                    with runner._session_states_lock:
                        st = runner._session_states.get(sk)
                        if st is None:
                            st = SessionState()
                            runner._session_states[sk] = st
                        return st

                runner._session_state = _zt_session_state
                runner._peek_session_state = lambda sk: runner._session_states.get(sk)
                record_delivered_turn_reply(
                    runner,
                    "turn-zt-host",
                    DeliveredTurnReply(
                        session_key=entry.session_key,
                        platform="telegram",
                        chat_id="7777",
                        segment_ids=("msg-zt-1",),
                    ),
                )
                monkeypatch.setattr(gw_run_mod, "_gateway_runner_ref", lambda: runner)
                monkeypatch.setattr(
                    GatewayRunner,
                    "_plugin_messaging_session_owned",
                    lambda _self, _sk, *, plugin_home=None, **_kw: (
                        plugin_home is None or Path(plugin_home).resolve() == home.resolve()
                    ),
                )

                mgr = plugins_mod.PluginManager()
                plugins_mod._plugin_manager = mgr
                mgr.discover_and_load(force=True)
                host_inst = getattr(mgr, "_plugin_host_instance", None)
                assert host_inst is not None
                assert host_inst.alive is True
                parent_ctx = host_inst._contexts["hermes-reflexion"]
                host_llm = _GroundingLlm()
                parent_ctx._llm = host_llm

                # Zero post_tool_call hooks invoked — turn_grounding alone crosses PluginHost IPC!
                with scoped_session_key(entry.session_key):
                    mgr.invoke_hook(
                        "pre_llm_call",
                        session_id=entry.session_id,
                        task_id="task-zt-host",
                        turn_id="turn-zt-host",
                        user_message="Did pytest pass and what port is configured?",
                        model="claude-sonnet-4-6",
                        platform="telegram",
                    )
                    assert (
                        mgr.invoke_hook(
                            "transform_llm_output",
                            response_text="Yes, pytest passed and the port is 8080.",
                            session_id=entry.session_id,
                            model="claude-sonnet-4-6",
                            platform="telegram",
                            turn_id="turn-zt-host",
                            turn_grounding=structured_grounding,
                        )
                        == []
                    )
                    mgr.invoke_hook(
                        "post_llm_call",
                        session_id=entry.session_id,
                        task_id="task-zt-host",
                        turn_id="turn-zt-host",
                        user_message="Did pytest pass and what port is configured?",
                        assistant_response="Yes, pytest passed and the port is 8080.",
                        model="claude-sonnet-4-6",
                        platform="telegram",
                        turn_grounding=structured_grounding,
                    )
                mgr.invoke_hook(
                    "on_session_end",
                    session_id=entry.session_id,
                    task_id="task-zt-host",
                    turn_id="turn-zt-host",
                    completed=True,
                )
                mgr.invoke_hook("on_session_finalize", session_id=entry.session_id)

                assert len(zt_adapter.edits) == 1
                assert zt_adapter.edits[0][1] == "msg-zt-1"
                assert zt_adapter.edits[0][2].startswith(
                    "The configured server port is 5432 and the prior pytest run had 2 failures."
                    "\n\n♻️ corrected in "
                )
                assert (
                    cached_agent._session_messages[-1]["content"]
                    == "The configured server port is 5432 and the prior pytest run had 2 failures."
                )
                assert "HISTORICAL_PRIOR_TURN_CONTEXT" in host_llm.calls[0][1]
                assert "memory_prefetch" in host_llm.calls[0][1]

                ev_zt = read_jsonl_tail(Path(parent_ctx.state.data_dir) / "telemetry.jsonl", limit=1)[-1]
                assert ev_zt["outcome"] == OUTCOME_PATCHED
                assert ev_zt["evidence_items"] == 2
                assert ASYNC_EDIT_IN_PLACE in ev_zt["codes"]
                assert ASYNC_EDIT_PERSISTED in ev_zt["codes"]
            finally:
                gw_loop.call_soon_threadsafe(gw_loop.stop)
                loop_thread.join(timeout=2.0)
                gw_loop.close()
    finally:
        teardown_plugin_manager(plugins_mod, mgr)
        plugins_mod._plugin_manager = orig_mgr
        _clear_hermes_config_caches(cfg_mod)




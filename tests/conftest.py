"""Suite-wide hermetic profile, plugin-registry, and config-cache isolation fixtures.

Ensures every test in ``tests/`` executes against an isolated per-test ``HOME``, ``HERMES_HOME``,
and empty bundled-plugin directory — even when ``pytest`` is invoked outside ``hermes-agent``'s
root ``conftest.py``, when an ambient ``~/.hermes/plugins/hermes-reflexion`` install is already
enabled on disk, or when ``hermes_cli.plugins._ensure_plugins_discovered()`` has already populated
``_plugin_manager`` in the current Python process.
"""

from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

# Test-harness infrastructure markers set by hermes-agent's root conftest.py that must remain intact
# while all other ambient HERMES_* session/profile/behavioral variables are scrubbed per test.
_PRESERVED_HERMES_TEST_ENV_VARS: frozenset[str] = frozenset({
    "HERMES_TEST_ISOLATION",
    "HERMES_TEST_SANDBOX_HOME",
    "HERMES_GATEWAY_LOCK_DIR",
})


def _restore_dict_in_place(target: Any, snapshot: dict[Any, Any]) -> None:
    if isinstance(target, dict):
        target.clear()
        target.update(snapshot)


def teardown_plugin_manager(plugins_mod: Any, mgr: Any) -> None:
    """Unload a test ``PluginManager``, evict its ``hermes_plugins.*`` submodules, and stop any host."""
    if mgr is None:
        return
    clear_submods = getattr(plugins_mod, "_clear_plugin_submodules", None)
    if callable(clear_submods):
        with contextlib.suppress(Exception):
            clear_submods(mgr)
    unload_fn = getattr(mgr, "unload", None)
    if callable(unload_fn):
        with contextlib.suppress(Exception):
            unload_fn()
    host_inst = getattr(mgr, "_plugin_host_instance", None)
    if host_inst is not None and callable(getattr(host_inst, "shutdown", None)):
        with contextlib.suppress(Exception):
            host_inst.shutdown()
    by_home = getattr(plugins_mod, "_plugin_managers_by_home", None)
    if isinstance(by_home, dict):
        stale_keys = [k for k, v in list(by_home.items()) if v is mgr or k == getattr(mgr, "scope_key", "")]
        for key in stale_keys:
            by_home.pop(key, None)


@pytest.fixture(autouse=True)
def _hermetic_hermes_test_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Isolate ``HOME``, ``HERMES_HOME``, and Hermes in-process caches/registries around every test."""
    os_home = tmp_path / "os-home"
    os_home.mkdir(exist_ok=True)
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir(exist_ok=True)
    empty_bundled = tmp_path / "bundled"
    empty_bundled.mkdir(exist_ok=True)

    for var_name in list(os.environ):
        if var_name.startswith("HERMES_") and var_name not in _PRESERVED_HERMES_TEST_ENV_VARS:
            monkeypatch.delenv(var_name, raising=False)
    monkeypatch.setenv("HOME", str(os_home))
    if sys.platform == "win32":
        monkeypatch.setenv("USERPROFILE", str(os_home))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("HERMES_DISABLE_LAZY_INSTALLS", "1")

    try:
        import hermes_constants as hc_mod  # stdlib-only inside hermes-agent
    except ModuleNotFoundError:
        hc_mod = None  # type: ignore[assignment]

    orig_home_keys: dict[str, str] = (
        dict(getattr(hc_mod, "_HOME_KEY_CACHE", {})) if hc_mod is not None else {}
    )
    orig_root_memo: Any = (
        getattr(hc_mod, "_default_hermes_root_memo", None) if hc_mod is not None else None
    )
    orig_pinned_home: Any = (
        getattr(hc_mod, "_PINNED_PROCESS_HERMES_HOME", None) if hc_mod is not None else None
    )
    if hc_mod is not None and hasattr(hc_mod, "_PINNED_PROCESS_HERMES_HOME"):
        hc_mod._PINNED_PROCESS_HERMES_HOME = None

    pre_plugins_mod = sys.modules.get("hermes_cli.plugins")
    orig_mgr: Any = getattr(pre_plugins_mod, "_plugin_manager", None) if pre_plugins_mod else None
    orig_by_home: dict[str, Any] = (
        dict(getattr(pre_plugins_mod, "_plugin_managers_by_home", {})) if pre_plugins_mod else {}
    )
    orig_bare_scope: dict[str, str] = (
        dict(getattr(pre_plugins_mod, "_BARE_MODULE_SCOPE", {})) if pre_plugins_mod else {}
    )
    if pre_plugins_mod is not None:
        pre_plugins_mod._plugin_manager = None
        if isinstance(getattr(pre_plugins_mod, "_plugin_managers_by_home", None), dict):
            pre_plugins_mod._plugin_managers_by_home.clear()
        if isinstance(getattr(pre_plugins_mod, "_BARE_MODULE_SCOPE", None), dict):
            pre_plugins_mod._BARE_MODULE_SCOPE.clear()
        if hasattr(pre_plugins_mod, "get_bundled_plugins_dir"):
            monkeypatch.setattr(pre_plugins_mod, "get_bundled_plugins_dir", lambda: empty_bundled)

    pre_cfg_mod = sys.modules.get("hermes_cli.config")
    orig_load_cfg_cache: dict[str, Any] = (
        dict(getattr(pre_cfg_mod, "_LOAD_CONFIG_CACHE", {})) if pre_cfg_mod else {}
    )
    orig_raw_cfg_cache: dict[str, Any] = (
        dict(getattr(pre_cfg_mod, "_RAW_CONFIG_CACHE", {})) if pre_cfg_mod else {}
    )
    orig_last_expanded_cfg_cache: dict[str, Any] = (
        dict(getattr(pre_cfg_mod, "_LAST_EXPANDED_CONFIG_BY_PATH", {})) if pre_cfg_mod else {}
    )
    if pre_cfg_mod is not None:
        for _cfg_cache_attr in (
            "_LOAD_CONFIG_CACHE",
            "_RAW_CONFIG_CACHE",
            "_LAST_EXPANDED_CONFIG_BY_PATH",
        ):
            if isinstance(getattr(pre_cfg_mod, _cfg_cache_attr, None), dict):
                getattr(pre_cfg_mod, _cfg_cache_attr).clear()

    pre_ms_mod = sys.modules.get("hermes_cli.managed_scope")
    orig_ms_cfg_cache: dict[str, Any] = (
        dict(getattr(pre_ms_mod, "_CONFIG_CACHE", {})) if pre_ms_mod else {}
    )
    if pre_ms_mod is not None and isinstance(getattr(pre_ms_mod, "_CONFIG_CACHE", None), dict):
        pre_ms_mod._CONFIG_CACHE.clear()

    pre_prov_mod = sys.modules.get("providers")
    orig_home_layers: dict[str, Any] = (
        dict(getattr(pre_prov_mod, "_HOME_LAYERS", {})) if pre_prov_mod else {}
    )

    pre_redact_mod = sys.modules.get("agent.redact")
    orig_env_policy: dict[Any, Any] = (
        dict(getattr(pre_redact_mod, "_ENV_POLICY_BY_HOME", {})) if pre_redact_mod else {}
    )
    orig_cfg_policy: dict[Any, Any] = (
        dict(getattr(pre_redact_mod, "_CONFIG_POLICY_BY_HOME", {})) if pre_redact_mod else {}
    )

    pre_plugin_sys_mods: dict[str, Any] = {
        name: sys.modules.pop(name)
        for name in list(sys.modules)
        if name == "hermes_plugins" or name.startswith("hermes_plugins.")
    }
    had_compat_entry = "hermes_reflexion_compat_entry" in sys.modules

    try:
        yield
    finally:
        plugins_mod = sys.modules.get("hermes_cli.plugins")
        if plugins_mod is not None:
            orig_mgr_ids = {id(m) for m in orig_by_home.values()}
            if orig_mgr is not None:
                orig_mgr_ids.add(id(orig_mgr))
            live_mgrs = list(getattr(plugins_mod, "_plugin_managers_by_home", {}).values())
            cur_mgr = getattr(plugins_mod, "_plugin_manager", None)
            if cur_mgr is not None:
                live_mgrs.append(cur_mgr)
            seen_ids: set[int] = set()
            for candidate in live_mgrs:
                if candidate is None or id(candidate) in orig_mgr_ids or id(candidate) in seen_ids:
                    continue
                seen_ids.add(id(candidate))
                teardown_plugin_manager(plugins_mod, candidate)
            _restore_dict_in_place(getattr(plugins_mod, "_plugin_managers_by_home", None), orig_by_home)
            plugins_mod._plugin_manager = orig_mgr
            _restore_dict_in_place(getattr(plugins_mod, "_BARE_MODULE_SCOPE", None), orig_bare_scope)

        for mod_name in list(sys.modules):
            if mod_name == "hermes_plugins" or mod_name.startswith("hermes_plugins."):
                sys.modules.pop(mod_name, None)
        for mod_name, mod_obj in pre_plugin_sys_mods.items():
            sys.modules[mod_name] = mod_obj
        if not had_compat_entry:
            sys.modules.pop("hermes_reflexion_compat_entry", None)

        cfg_mod = sys.modules.get("hermes_cli.config")
        if cfg_mod is not None:
            _restore_dict_in_place(getattr(cfg_mod, "_LOAD_CONFIG_CACHE", None), orig_load_cfg_cache)
            _restore_dict_in_place(getattr(cfg_mod, "_RAW_CONFIG_CACHE", None), orig_raw_cfg_cache)
            _restore_dict_in_place(
                getattr(cfg_mod, "_LAST_EXPANDED_CONFIG_BY_PATH", None),
                orig_last_expanded_cfg_cache,
            )

        ms_mod = sys.modules.get("hermes_cli.managed_scope")
        if ms_mod is not None:
            _restore_dict_in_place(getattr(ms_mod, "_CONFIG_CACHE", None), orig_ms_cfg_cache)

        prov_mod = sys.modules.get("providers")
        if prov_mod is not None:
            _restore_dict_in_place(getattr(prov_mod, "_HOME_LAYERS", None), orig_home_layers)

        redact_mod = sys.modules.get("agent.redact")
        if redact_mod is not None:
            _restore_dict_in_place(getattr(redact_mod, "_ENV_POLICY_BY_HOME", None), orig_env_policy)
            _restore_dict_in_place(getattr(redact_mod, "_CONFIG_POLICY_BY_HOME", None), orig_cfg_policy)

        hc_after = sys.modules.get("hermes_constants")
        if hc_after is not None:
            _restore_dict_in_place(getattr(hc_after, "_HOME_KEY_CACHE", None), orig_home_keys)
            if hasattr(hc_after, "_default_hermes_root_memo"):
                hc_after._default_hermes_root_memo = orig_root_memo
            if hasattr(hc_after, "_PINNED_PROCESS_HERMES_HOME"):
                hc_after._PINNED_PROCESS_HERMES_HOME = orig_pinned_home

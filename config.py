"""Typed configuration, gateway streaming detection, and 2s profile cache for ``hermes-reflexion``."""

from __future__ import annotations

import copy
import json
import math
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    from .constants import (
        CLI_PATCH_STYLES,
        CONFIG_CACHE_TTL_SECONDS,
        DEFAULT_CLI_PATCH_STYLE,
        DEFAULT_ASYNC_EDIT_MAX_AGE_MS,
        DEFAULT_CORRECTION_FOLLOWUP_DELAY_MS,
        DEFAULT_CORRECTION_FOLLOWUP_TEMPLATE,
        CORRECTION_SCOPES,
        DEFAULT_CORRECTION_SCOPE,
        DEFAULT_CORRECTION_SHOW_LATENCY,
        MAX_ASYNC_EDIT_MAX_AGE_MS,
        MAX_CORRECTION_FOLLOWUP_DELAY_MS,
        MIN_ASYNC_EDIT_MAX_AGE_MS,
        MIN_CORRECTION_FOLLOWUP_DELAY_MS,
        DEFAULT_CROSS_SESSION_MEMORY,
        DEFAULT_ENABLE_IN_TURN_PRE_VERIFY,
        DEFAULT_ENABLE_LLM_VERIFIER,
        DEFAULT_EVALUATE_SUBAGENTS,
        DEFAULT_FLAG_CONFIDENCE_THRESHOLD,
        DEFAULT_HOOK_CALLBACK_TIMEOUT_SECONDS,
        DEFAULT_KPI_LOG_INTERVAL_TURNS,
        DEFAULT_MAX_REFLEXION_ITERATIONS,
        DEFAULT_MEMORY_TTL_HOURS,
        DEFAULT_MEMORY_WINDOW_OMEGA,
        DEFAULT_MIN_TOOL_CALLS_FOR_LLM,
        DEFAULT_ASYNC_REFLECTOR_TIMEOUT_MS,
        DEFAULT_REFLECTOR_TIMEOUT_MS,
        DEFAULT_ROLLING_WINDOW,
        DEFAULT_STREAM_MODE,
        DEFAULT_TOTAL_BUDGET_MS,
        DEFAULT_VERIFIER_TIMEOUT_MS,
        DEFAULT_VERIFY_TOOLLESS_TURNS,
        MAX_FLAG_CONFIDENCE_THRESHOLD,
        MAX_HOOK_CALLBACK_TIMEOUT_SECONDS,
        MAX_KPI_LOG_INTERVAL_TURNS,
        MAX_MEMORY_TTL_HOURS,
        MAX_MEMORY_WINDOW_OMEGA,
        MAX_MIN_TOOL_CALLS_FOR_LLM,
        MAX_REFLEXION_ITERATIONS,
        MAX_ROLLING_WINDOW,
        MAX_STAGE_TIMEOUT_MS,
        MAX_TOTAL_BUDGET_MS,
        MIN_FLAG_CONFIDENCE_THRESHOLD,
        MIN_KPI_LOG_INTERVAL_TURNS,
        MIN_MEMORY_TTL_HOURS,
        MIN_MEMORY_WINDOW_OMEGA,
        MIN_MIN_TOOL_CALLS_FOR_LLM,
        MIN_REFLEXION_ITERATIONS,
        MIN_ROLLING_WINDOW,
        MIN_STAGE_TIMEOUT_MS,
        MIN_TOTAL_BUDGET_MS,
        STREAM_MODES,
    )
except ImportError:
    from constants import (  # type: ignore[no-redef]
        CLI_PATCH_STYLES,
        CONFIG_CACHE_TTL_SECONDS,
        DEFAULT_CLI_PATCH_STYLE,
        DEFAULT_ASYNC_EDIT_MAX_AGE_MS,
        DEFAULT_CORRECTION_FOLLOWUP_DELAY_MS,
        DEFAULT_CORRECTION_FOLLOWUP_TEMPLATE,
        CORRECTION_SCOPES,
        DEFAULT_CORRECTION_SCOPE,
        DEFAULT_CORRECTION_SHOW_LATENCY,
        MAX_ASYNC_EDIT_MAX_AGE_MS,
        MAX_CORRECTION_FOLLOWUP_DELAY_MS,
        MIN_ASYNC_EDIT_MAX_AGE_MS,
        MIN_CORRECTION_FOLLOWUP_DELAY_MS,
        DEFAULT_CROSS_SESSION_MEMORY,
        DEFAULT_ENABLE_IN_TURN_PRE_VERIFY,
        DEFAULT_ENABLE_LLM_VERIFIER,
        DEFAULT_EVALUATE_SUBAGENTS,
        DEFAULT_FLAG_CONFIDENCE_THRESHOLD,
        DEFAULT_HOOK_CALLBACK_TIMEOUT_SECONDS,
        DEFAULT_KPI_LOG_INTERVAL_TURNS,
        DEFAULT_MAX_REFLEXION_ITERATIONS,
        DEFAULT_MEMORY_TTL_HOURS,
        DEFAULT_MEMORY_WINDOW_OMEGA,
        DEFAULT_MIN_TOOL_CALLS_FOR_LLM,
        DEFAULT_ASYNC_REFLECTOR_TIMEOUT_MS,
        DEFAULT_REFLECTOR_TIMEOUT_MS,
        DEFAULT_ROLLING_WINDOW,
        DEFAULT_STREAM_MODE,
        DEFAULT_TOTAL_BUDGET_MS,
        DEFAULT_VERIFIER_TIMEOUT_MS,
        DEFAULT_VERIFY_TOOLLESS_TURNS,
        MAX_FLAG_CONFIDENCE_THRESHOLD,
        MAX_HOOK_CALLBACK_TIMEOUT_SECONDS,
        MAX_KPI_LOG_INTERVAL_TURNS,
        MAX_MEMORY_TTL_HOURS,
        MAX_MEMORY_WINDOW_OMEGA,
        MAX_MIN_TOOL_CALLS_FOR_LLM,
        MAX_REFLEXION_ITERATIONS,
        MAX_ROLLING_WINDOW,
        MAX_STAGE_TIMEOUT_MS,
        MAX_TOTAL_BUDGET_MS,
        MIN_FLAG_CONFIDENCE_THRESHOLD,
        MIN_KPI_LOG_INTERVAL_TURNS,
        MIN_MEMORY_TTL_HOURS,
        MIN_MEMORY_WINDOW_OMEGA,
        MIN_MIN_TOOL_CALLS_FOR_LLM,
        MIN_REFLEXION_ITERATIONS,
        MIN_ROLLING_WINDOW,
        MIN_STAGE_TIMEOUT_MS,
        MIN_TOTAL_BUDGET_MS,
        STREAM_MODES,
    )

__all__ = [
    "CachedProfileConfig",
    "ProfileConfigCache",
    "ReflexionConfig",
    "is_gateway_streaming_active",
    "resolve_hook_callback_timeout",
]

_TRUTHY_TOKENS = frozenset({"1", "true", "yes", "on"})
_FALSY_TOKENS = frozenset({"0", "false", "no", "off"})


def _as_int(val: Any, default: int, *, minimum: int, maximum: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    if isinstance(val, float) and not math.isfinite(val):
        return default
    try:
        parsed = int(val)
    except (TypeError, ValueError, OverflowError):
        return default
    if parsed < minimum:
        return minimum
    if parsed > maximum:
        return maximum
    return parsed


def _as_float(val: Any, default: float, *, minimum: float, maximum: float) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        parsed = float(val)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(parsed):
        return default
    if parsed < minimum:
        return minimum
    if parsed > maximum:
        return maximum
    return parsed


def _as_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        if val == 1:
            return True
        if val == 0:
            return False
    if isinstance(val, str):
        token = val.strip().lower()
        if token in _TRUTHY_TOKENS:
            return True
        if token in _FALSY_TOKENS:
            return False
    return default


def _as_choice(val: Any, default: str, allowed: tuple[str, ...]) -> str:
    if not isinstance(val, str):
        return default
    normalized = val.strip().lower()
    return normalized if normalized in allowed else default


def _read_ctx_setting(ctx: Any, key: str, default: Any) -> Any:
    if ctx is None:
        return default
    getter = getattr(ctx, "get_config", None)
    if callable(getter):
        try:
            val = getter(key, default)
        except Exception:
            return default
        return default if val is None else val
    if isinstance(ctx, Mapping):
        val = ctx.get(key, default)
        return default if val is None else val
    val = getattr(ctx, key, default)
    return default if val is None else val


def _load_readonly_host_config() -> dict[str, Any]:
    """Read Hermes host config without mutating the shared readonly cache."""
    try:
        from hermes_cli.config import load_config_readonly

        loaded = load_config_readonly()
        if isinstance(loaded, Mapping):
            return copy.deepcopy(dict(loaded))
    except Exception:
        pass
    return {}


@dataclass(frozen=True)
class ReflexionConfig:
    """Immutable runtime settings for ``hermes-reflexion`` (Plan §7)."""

    stream_mode: str = DEFAULT_STREAM_MODE
    enable_llm_verifier: bool = DEFAULT_ENABLE_LLM_VERIFIER
    enable_in_turn_pre_verify: bool = DEFAULT_ENABLE_IN_TURN_PRE_VERIFY
    max_reflexion_iterations: int = DEFAULT_MAX_REFLEXION_ITERATIONS
    min_tool_calls_for_llm: int = DEFAULT_MIN_TOOL_CALLS_FOR_LLM
    verify_toolless_turns: bool = DEFAULT_VERIFY_TOOLLESS_TURNS
    flag_confidence_threshold: float = DEFAULT_FLAG_CONFIDENCE_THRESHOLD
    total_budget_ms: int = DEFAULT_TOTAL_BUDGET_MS
    verifier_timeout_ms: int = DEFAULT_VERIFIER_TIMEOUT_MS
    reflector_timeout_ms: int = DEFAULT_REFLECTOR_TIMEOUT_MS
    async_reflector_timeout_ms: int = DEFAULT_ASYNC_REFLECTOR_TIMEOUT_MS
    memory_window_omega: int = DEFAULT_MEMORY_WINDOW_OMEGA
    memory_ttl_hours: int = DEFAULT_MEMORY_TTL_HOURS
    cross_session_memory: bool = DEFAULT_CROSS_SESSION_MEMORY
    cli_stream_patch_style: str = DEFAULT_CLI_PATCH_STYLE
    kpi_log_interval_turns: int = DEFAULT_KPI_LOG_INTERVAL_TURNS
    rolling_window: int = DEFAULT_ROLLING_WINDOW
    evaluate_subagents: bool = DEFAULT_EVALUATE_SUBAGENTS
    correction_show_latency: bool = DEFAULT_CORRECTION_SHOW_LATENCY
    correction_followup_template: str = DEFAULT_CORRECTION_FOLLOWUP_TEMPLATE
    correction_followup_delay_ms: int = DEFAULT_CORRECTION_FOLLOWUP_DELAY_MS
    correction_scope: str = DEFAULT_CORRECTION_SCOPE
    async_edit_max_age_ms: int = DEFAULT_ASYNC_EDIT_MAX_AGE_MS

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "stream_mode",
            _as_choice(self.stream_mode, DEFAULT_STREAM_MODE, STREAM_MODES),
        )
        object.__setattr__(
            self,
            "enable_llm_verifier",
            _as_bool(self.enable_llm_verifier, DEFAULT_ENABLE_LLM_VERIFIER),
        )
        object.__setattr__(
            self,
            "enable_in_turn_pre_verify",
            _as_bool(self.enable_in_turn_pre_verify, DEFAULT_ENABLE_IN_TURN_PRE_VERIFY),
        )
        object.__setattr__(
            self,
            "max_reflexion_iterations",
            _as_int(
                self.max_reflexion_iterations,
                DEFAULT_MAX_REFLEXION_ITERATIONS,
                minimum=MIN_REFLEXION_ITERATIONS,
                maximum=MAX_REFLEXION_ITERATIONS,
            ),
        )
        object.__setattr__(
            self,
            "min_tool_calls_for_llm",
            _as_int(
                self.min_tool_calls_for_llm,
                DEFAULT_MIN_TOOL_CALLS_FOR_LLM,
                minimum=MIN_MIN_TOOL_CALLS_FOR_LLM,
                maximum=MAX_MIN_TOOL_CALLS_FOR_LLM,
            ),
        )
        object.__setattr__(
            self,
            "verify_toolless_turns",
            _as_bool(self.verify_toolless_turns, DEFAULT_VERIFY_TOOLLESS_TURNS),
        )
        object.__setattr__(
            self,
            "flag_confidence_threshold",
            _as_float(
                self.flag_confidence_threshold,
                DEFAULT_FLAG_CONFIDENCE_THRESHOLD,
                minimum=MIN_FLAG_CONFIDENCE_THRESHOLD,
                maximum=MAX_FLAG_CONFIDENCE_THRESHOLD,
            ),
        )
        object.__setattr__(
            self,
            "total_budget_ms",
            _as_int(
                self.total_budget_ms,
                DEFAULT_TOTAL_BUDGET_MS,
                minimum=MIN_TOTAL_BUDGET_MS,
                maximum=MAX_TOTAL_BUDGET_MS,
            ),
        )
        object.__setattr__(
            self,
            "verifier_timeout_ms",
            _as_int(
                self.verifier_timeout_ms,
                DEFAULT_VERIFIER_TIMEOUT_MS,
                minimum=MIN_STAGE_TIMEOUT_MS,
                maximum=MAX_STAGE_TIMEOUT_MS,
            ),
        )
        object.__setattr__(
            self,
            "reflector_timeout_ms",
            _as_int(
                self.reflector_timeout_ms,
                DEFAULT_REFLECTOR_TIMEOUT_MS,
                minimum=MIN_STAGE_TIMEOUT_MS,
                maximum=MAX_STAGE_TIMEOUT_MS,
            ),
        )
        object.__setattr__(
            self,
            "async_reflector_timeout_ms",
            _as_int(
                self.async_reflector_timeout_ms,
                DEFAULT_ASYNC_REFLECTOR_TIMEOUT_MS,
                minimum=MIN_STAGE_TIMEOUT_MS,
                maximum=MAX_STAGE_TIMEOUT_MS,
            ),
        )
        object.__setattr__(
            self,
            "memory_window_omega",
            _as_int(
                self.memory_window_omega,
                DEFAULT_MEMORY_WINDOW_OMEGA,
                minimum=MIN_MEMORY_WINDOW_OMEGA,
                maximum=MAX_MEMORY_WINDOW_OMEGA,
            ),
        )
        object.__setattr__(
            self,
            "memory_ttl_hours",
            _as_int(
                self.memory_ttl_hours,
                DEFAULT_MEMORY_TTL_HOURS,
                minimum=MIN_MEMORY_TTL_HOURS,
                maximum=MAX_MEMORY_TTL_HOURS,
            ),
        )
        object.__setattr__(
            self,
            "cross_session_memory",
            _as_bool(self.cross_session_memory, DEFAULT_CROSS_SESSION_MEMORY),
        )
        object.__setattr__(
            self,
            "cli_stream_patch_style",
            _as_choice(self.cli_stream_patch_style, DEFAULT_CLI_PATCH_STYLE, CLI_PATCH_STYLES),
        )
        object.__setattr__(
            self,
            "kpi_log_interval_turns",
            _as_int(
                self.kpi_log_interval_turns,
                DEFAULT_KPI_LOG_INTERVAL_TURNS,
                minimum=MIN_KPI_LOG_INTERVAL_TURNS,
                maximum=MAX_KPI_LOG_INTERVAL_TURNS,
            ),
        )
        object.__setattr__(
            self,
            "rolling_window",
            _as_int(
                self.rolling_window,
                DEFAULT_ROLLING_WINDOW,
                minimum=MIN_ROLLING_WINDOW,
                maximum=MAX_ROLLING_WINDOW,
            ),
        )
        object.__setattr__(
            self,
            "evaluate_subagents",
            _as_bool(self.evaluate_subagents, DEFAULT_EVALUATE_SUBAGENTS),
        )
        object.__setattr__(
            self,
            "correction_show_latency",
            _as_bool(self.correction_show_latency, DEFAULT_CORRECTION_SHOW_LATENCY),
        )
        _tmpl = self.correction_followup_template
        object.__setattr__(
            self,
            "correction_followup_template",
            _tmpl if isinstance(_tmpl, str) and _tmpl.strip() else DEFAULT_CORRECTION_FOLLOWUP_TEMPLATE,
        )
        object.__setattr__(
            self,
            "correction_followup_delay_ms",
            _as_int(
                self.correction_followup_delay_ms,
                DEFAULT_CORRECTION_FOLLOWUP_DELAY_MS,
                minimum=MIN_CORRECTION_FOLLOWUP_DELAY_MS,
                maximum=MAX_CORRECTION_FOLLOWUP_DELAY_MS,
            ),
        )
        object.__setattr__(
            self,
            "correction_scope",
            _as_choice(self.correction_scope, DEFAULT_CORRECTION_SCOPE, CORRECTION_SCOPES),
        )
        object.__setattr__(
            self,
            "async_edit_max_age_ms",
            _as_int(
                self.async_edit_max_age_ms,
                DEFAULT_ASYNC_EDIT_MAX_AGE_MS,
                minimum=MIN_ASYNC_EDIT_MAX_AGE_MS,
                maximum=MAX_ASYNC_EDIT_MAX_AGE_MS,
            ),
        )

    @classmethod
    def from_ctx(cls, ctx: Any) -> ReflexionConfig:
        """Build a clamped ``ReflexionConfig`` from a Hermes ``PluginContext`` or mapping."""
        return cls(
            stream_mode=_read_ctx_setting(ctx, "stream_mode", DEFAULT_STREAM_MODE),
            correction_show_latency=_read_ctx_setting(
                ctx, "correction_show_latency", DEFAULT_CORRECTION_SHOW_LATENCY
            ),
            correction_followup_template=_read_ctx_setting(
                ctx, "correction_followup_template", DEFAULT_CORRECTION_FOLLOWUP_TEMPLATE
            ),
            correction_followup_delay_ms=_read_ctx_setting(
                ctx, "correction_followup_delay_ms", DEFAULT_CORRECTION_FOLLOWUP_DELAY_MS
            ),
            correction_scope=_read_ctx_setting(ctx, "correction_scope", DEFAULT_CORRECTION_SCOPE),
            async_edit_max_age_ms=_read_ctx_setting(
                ctx, "async_edit_max_age_ms", DEFAULT_ASYNC_EDIT_MAX_AGE_MS
            ),
            enable_llm_verifier=_read_ctx_setting(ctx, "enable_llm_verifier", DEFAULT_ENABLE_LLM_VERIFIER),
            enable_in_turn_pre_verify=_read_ctx_setting(
                ctx, "enable_in_turn_pre_verify", DEFAULT_ENABLE_IN_TURN_PRE_VERIFY
            ),
            max_reflexion_iterations=_read_ctx_setting(
                ctx, "max_reflexion_iterations", DEFAULT_MAX_REFLEXION_ITERATIONS
            ),
            min_tool_calls_for_llm=_read_ctx_setting(
                ctx, "min_tool_calls_for_llm", DEFAULT_MIN_TOOL_CALLS_FOR_LLM
            ),
            verify_toolless_turns=_read_ctx_setting(
                ctx, "verify_toolless_turns", DEFAULT_VERIFY_TOOLLESS_TURNS
            ),
            flag_confidence_threshold=_read_ctx_setting(
                ctx, "flag_confidence_threshold", DEFAULT_FLAG_CONFIDENCE_THRESHOLD
            ),
            total_budget_ms=_read_ctx_setting(ctx, "total_budget_ms", DEFAULT_TOTAL_BUDGET_MS),
            verifier_timeout_ms=_read_ctx_setting(ctx, "verifier_timeout_ms", DEFAULT_VERIFIER_TIMEOUT_MS),
            reflector_timeout_ms=_read_ctx_setting(
                ctx, "reflector_timeout_ms", DEFAULT_REFLECTOR_TIMEOUT_MS
            ),
            async_reflector_timeout_ms=_read_ctx_setting(
                ctx, "async_reflector_timeout_ms", DEFAULT_ASYNC_REFLECTOR_TIMEOUT_MS
            ),
            memory_window_omega=_read_ctx_setting(ctx, "memory_window_omega", DEFAULT_MEMORY_WINDOW_OMEGA),
            memory_ttl_hours=_read_ctx_setting(ctx, "memory_ttl_hours", DEFAULT_MEMORY_TTL_HOURS),
            cross_session_memory=_read_ctx_setting(ctx, "cross_session_memory", DEFAULT_CROSS_SESSION_MEMORY),
            cli_stream_patch_style=_read_ctx_setting(
                ctx, "cli_stream_patch_style", DEFAULT_CLI_PATCH_STYLE
            ),
            kpi_log_interval_turns=_read_ctx_setting(
                ctx, "kpi_log_interval_turns", DEFAULT_KPI_LOG_INTERVAL_TURNS
            ),
            rolling_window=_read_ctx_setting(ctx, "rolling_window", DEFAULT_ROLLING_WINDOW),
            evaluate_subagents=_read_ctx_setting(ctx, "evaluate_subagents", DEFAULT_EVALUATE_SUBAGENTS),
        )

    def effective_budget_ms(self, hook_timeout_s: float) -> int:
        """Return effective turn budget in ms, staying below 0.5 * hook_timeout_s when enabled (P0-1)."""
        if isinstance(hook_timeout_s, bool):
            return self.total_budget_ms
        try:
            timeout_val = float(hook_timeout_s)
        except (TypeError, ValueError, OverflowError):
            return self.total_budget_ms
        if not math.isfinite(timeout_val) or timeout_val <= 0.0:
            return self.total_budget_ms
        hook_cap_ms = max(MIN_TOTAL_BUDGET_MS, int(timeout_val * 500))
        return min(self.total_budget_ms, hook_cap_ms)


def resolve_hook_callback_timeout(raw_cfg: Mapping[str, Any] | None = None) -> float:
    """Resolve ``plugins.hook_callback_timeout`` (fallback 30.0s, preserving ``<= 0.0`` disabled mode)."""
    cfg_map: Mapping[str, Any]
    if raw_cfg is None:
        cfg_map = _load_readonly_host_config()
    elif isinstance(raw_cfg, Mapping):
        cfg_map = raw_cfg
    else:
        return DEFAULT_HOOK_CALLBACK_TIMEOUT_SECONDS

    plugins_cfg = cfg_map.get("plugins")
    if not isinstance(plugins_cfg, Mapping):
        return DEFAULT_HOOK_CALLBACK_TIMEOUT_SECONDS
    raw_val = plugins_cfg.get("hook_callback_timeout")
    if raw_val is None or isinstance(raw_val, bool):
        return DEFAULT_HOOK_CALLBACK_TIMEOUT_SECONDS
    try:
        timeout = float(raw_val)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_HOOK_CALLBACK_TIMEOUT_SECONDS
    if not math.isfinite(timeout):
        return DEFAULT_HOOK_CALLBACK_TIMEOUT_SECONDS
    if timeout <= 0.0:
        return timeout
    if timeout > MAX_HOOK_CALLBACK_TIMEOUT_SECONDS:
        return MAX_HOOK_CALLBACK_TIMEOUT_SECONDS
    return timeout


def _normalize_transport_token(value: Any) -> str:
    """Mirror ``gateway.config._normalize_transport_token`` (YAML 1.1 ``off`` -> ``False`` -> ``"off"``)."""
    if value is None:
        return "auto"
    if isinstance(value, bool):
        return "auto" if value else "off"
    return str(value).strip().lower() or "auto"


def _coerce_optional_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _TRUTHY_TOKENS:
            return True
        if token in _FALSY_TOKENS:
            return False
    return bool(value)


def _stdlib_streaming_enabled_for(streaming_dict: Mapping[str, Any], plat_override: Any) -> bool:
    """Pure-stdlib fallback matching ``gateway.config.StreamingConfig.from_dict(...).enabled_for(...)``."""
    if not streaming_dict:
        return False
    raw_transport = streaming_dict.get("transport")
    raw_mode = streaming_dict.get("mode")
    if "enabled" in streaming_dict:
        enabled = _as_bool(streaming_dict.get("enabled"), False)
    else:
        enabled = raw_mode is not None and _normalize_transport_token(raw_mode) != "off"
    transport = _normalize_transport_token(raw_transport if raw_transport is not None else raw_mode)
    globally_enabled = bool(enabled) and transport != "off"
    coerced_override = _coerce_optional_bool(plat_override)
    return globally_enabled and (coerced_override is None or coerced_override)


def is_gateway_streaming_active(
    platform: str,
    raw_cfg: Mapping[str, Any] | None = None,
    hermes_home: Path | None = None,
) -> bool:
    """Return whether live gateway token streaming is active for ``platform`` (Plan §4.3, P1-B).

    Fails safe to ``True`` on any unexpected configuration parse/IO error so single-bubble
    edit guards stay protective when streaming state cannot be determined.
    """
    try:
        plat = (platform or "").strip().lower()
        cfg_map: Mapping[str, Any]
        if raw_cfg is None:
            cfg_map = _load_readonly_host_config()
        elif isinstance(raw_cfg, Mapping):
            cfg_map = raw_cfg
        else:
            return True

        streaming_dict: dict[str, Any] = {}
        top_streaming = cfg_map.get("streaming")
        gw_section = cfg_map.get("gateway")
        if isinstance(top_streaming, Mapping):
            streaming_dict = dict(top_streaming)
        elif isinstance(gw_section, Mapping) and isinstance(gw_section.get("streaming"), Mapping):
            streaming_dict = dict(gw_section["streaming"])
        else:
            resolved_home = Path(hermes_home) if hermes_home is not None else None
            if resolved_home is None:
                try:
                    from hermes_constants import get_hermes_home

                    resolved_home = Path(get_hermes_home())
                except Exception:
                    resolved_home = None
            if resolved_home is not None:
                gw_json_path = resolved_home / "gateway.json"
                if gw_json_path.is_file():
                    gw_data = json.loads(gw_json_path.read_text(encoding="utf-8"))
                    if isinstance(gw_data, Mapping) and isinstance(gw_data.get("streaming"), Mapping):
                        streaming_dict = dict(gw_data["streaming"])

        plat_override: Any = None
        if plat:
            display_cfg = cfg_map.get("display")
            platforms_cfg = display_cfg.get("platforms") if isinstance(display_cfg, Mapping) else None
            plat_cfg = platforms_cfg.get(plat) if isinstance(platforms_cfg, Mapping) else None
            if isinstance(plat_cfg, Mapping) and "streaming" in plat_cfg:
                plat_override = _coerce_optional_bool(plat_cfg.get("streaming"))

        try:
            from gateway.config import StreamingConfig

            scfg = StreamingConfig.from_dict(streaming_dict)
            return bool(scfg.enabled_for(plat_override))
        except ImportError:
            return _stdlib_streaming_enabled_for(streaming_dict, plat_override)
    except Exception:
        return True


@dataclass
class CachedProfileConfig:
    """Per-profile cached configuration snapshot (2.0s monotonic TTL)."""

    cfg: ReflexionConfig
    hook_timeout_s: float
    raw_host_cfg: dict[str, Any]
    hermes_home: Path
    expires_at: float
    _streaming_by_platform: dict[str, bool] = field(default_factory=dict, repr=False)

    def is_streaming(self, platform: str) -> bool:
        """Return cached ``is_gateway_streaming_active`` verdict for ``platform``."""
        plat = (platform or "").strip().lower()
        cached = self._streaming_by_platform.get(plat)
        if cached is not None:
            return cached
        active = is_gateway_streaming_active(
            plat,
            raw_cfg=self.raw_host_cfg,
            hermes_home=self.hermes_home,
        )
        self._streaming_by_platform[plat] = active
        return active

    def effective_budget_ms(self) -> int:
        """Return effective turn budget clamped against ``hook_timeout_s`` when positive."""
        return self.cfg.effective_budget_ms(self.hook_timeout_s)


class ProfileConfigCache:
    """Thread-safe monotonic TTL cache of ``CachedProfileConfig`` keyed by ``data_dir`` (P1-5)."""

    def __init__(self, ttl_seconds: float = CONFIG_CACHE_TTL_SECONDS) -> None:
        self._ttl_seconds = max(0.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._entries: dict[str, CachedProfileConfig] = {}

    def get(self, ctx: Any, data_dir: Path) -> CachedProfileConfig:
        """Return valid cached profile config or refresh once on TTL expiry."""
        resolved_dir = Path(data_dir).resolve(strict=False)
        cache_key = str(resolved_dir)
        now = time.monotonic()
        with self._lock:
            existing = self._entries.get(cache_key)
            if existing is not None and now < existing.expires_at:
                return existing

        cfg = ReflexionConfig.from_ctx(ctx)
        raw_host_cfg = _load_readonly_host_config()
        hook_timeout_s = resolve_hook_callback_timeout(raw_host_cfg if raw_host_cfg else None)
        hermes_home = resolved_dir.parent.parent
        refreshed = CachedProfileConfig(
            cfg=cfg,
            hook_timeout_s=hook_timeout_s,
            raw_host_cfg=raw_host_cfg,
            hermes_home=hermes_home,
            expires_at=time.monotonic() + self._ttl_seconds,
        )
        with self._lock:
            if len(self._entries) >= 64 and cache_key not in self._entries:
                cutoff = time.monotonic()
                expired_keys = [k for k, v in self._entries.items() if cutoff >= v.expires_at]
                for k in expired_keys:
                    self._entries.pop(k, None)
                if len(self._entries) >= 64:
                    self._entries.clear()
            self._entries[cache_key] = refreshed
        return refreshed

    def invalidate(self, data_dir: Path | None = None) -> None:
        """Drop one ``data_dir`` cache entry, or clear all entries when ``data_dir`` is ``None``."""
        with self._lock:
            if data_dir is None:
                self._entries.clear()
            else:
                key = str(Path(data_dir).resolve(strict=False))
                self._entries.pop(key, None)

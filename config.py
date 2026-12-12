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
    from . import constants as _c
except ImportError:
    import constants as _c  # type: ignore[no-redef]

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

    stream_mode: str = _c.DEFAULT_STREAM_MODE
    enable_llm_verifier: bool = _c.DEFAULT_ENABLE_LLM_VERIFIER
    enable_in_turn_pre_verify: bool = _c.DEFAULT_ENABLE_IN_TURN_PRE_VERIFY
    max_reflexion_iterations: int = _c.DEFAULT_MAX_REFLEXION_ITERATIONS
    min_tool_calls_for_llm: int = _c.DEFAULT_MIN_TOOL_CALLS_FOR_LLM
    verify_toolless_turns: bool = _c.DEFAULT_VERIFY_TOOLLESS_TURNS
    verify_turn_grounding: bool = _c.DEFAULT_VERIFY_TURN_GROUNDING
    prior_tool_grounding_turns: int = _c.DEFAULT_PRIOR_TOOL_GROUNDING_TURNS
    flag_confidence_threshold: float = _c.DEFAULT_FLAG_CONFIDENCE_THRESHOLD
    total_budget_ms: int = _c.DEFAULT_TOTAL_BUDGET_MS
    verifier_timeout_ms: int = _c.DEFAULT_VERIFIER_TIMEOUT_MS
    reflector_timeout_ms: int = _c.DEFAULT_REFLECTOR_TIMEOUT_MS
    async_reflector_timeout_ms: int = _c.DEFAULT_ASYNC_REFLECTOR_TIMEOUT_MS
    memory_window_omega: int = _c.DEFAULT_MEMORY_WINDOW_OMEGA
    memory_ttl_hours: int = _c.DEFAULT_MEMORY_TTL_HOURS
    cross_session_memory: bool = _c.DEFAULT_CROSS_SESSION_MEMORY
    cli_stream_patch_style: str = _c.DEFAULT_CLI_PATCH_STYLE
    kpi_log_interval_turns: int = _c.DEFAULT_KPI_LOG_INTERVAL_TURNS
    rolling_window: int = _c.DEFAULT_ROLLING_WINDOW
    evaluate_subagents: bool = _c.DEFAULT_EVALUATE_SUBAGENTS
    correction_show_latency: bool = _c.DEFAULT_CORRECTION_SHOW_LATENCY
    correction_followup_template: str = _c.DEFAULT_CORRECTION_FOLLOWUP_TEMPLATE
    correction_followup_delay_ms: int = _c.DEFAULT_CORRECTION_FOLLOWUP_DELAY_MS
    correction_scope: str = _c.DEFAULT_CORRECTION_SCOPE
    async_edit_max_age_ms: int = _c.DEFAULT_ASYNC_EDIT_MAX_AGE_MS

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "stream_mode",
            _as_choice(self.stream_mode, _c.DEFAULT_STREAM_MODE, _c.STREAM_MODES),
        )
        object.__setattr__(
            self,
            "enable_llm_verifier",
            _as_bool(self.enable_llm_verifier, _c.DEFAULT_ENABLE_LLM_VERIFIER),
        )
        object.__setattr__(
            self,
            "enable_in_turn_pre_verify",
            _as_bool(self.enable_in_turn_pre_verify, _c.DEFAULT_ENABLE_IN_TURN_PRE_VERIFY),
        )
        object.__setattr__(
            self,
            "max_reflexion_iterations",
            _as_int(
                self.max_reflexion_iterations,
                _c.DEFAULT_MAX_REFLEXION_ITERATIONS,
                minimum=_c.MIN_REFLEXION_ITERATIONS,
                maximum=_c.MAX_REFLEXION_ITERATIONS,
            ),
        )
        object.__setattr__(
            self,
            "min_tool_calls_for_llm",
            _as_int(
                self.min_tool_calls_for_llm,
                _c.DEFAULT_MIN_TOOL_CALLS_FOR_LLM,
                minimum=_c.MIN_MIN_TOOL_CALLS_FOR_LLM,
                maximum=_c.MAX_MIN_TOOL_CALLS_FOR_LLM,
            ),
        )
        object.__setattr__(
            self,
            "verify_toolless_turns",
            _as_bool(self.verify_toolless_turns, _c.DEFAULT_VERIFY_TOOLLESS_TURNS),
        )
        object.__setattr__(
            self,
            "verify_turn_grounding",
            _as_bool(self.verify_turn_grounding, _c.DEFAULT_VERIFY_TURN_GROUNDING),
        )
        object.__setattr__(
            self,
            "prior_tool_grounding_turns",
            _as_int(
                self.prior_tool_grounding_turns,
                _c.DEFAULT_PRIOR_TOOL_GROUNDING_TURNS,
                minimum=_c.MIN_PRIOR_TOOL_GROUNDING_TURNS,
                maximum=_c.MAX_PRIOR_TOOL_GROUNDING_TURNS,
            ),
        )
        object.__setattr__(
            self,
            "flag_confidence_threshold",
            _as_float(
                self.flag_confidence_threshold,
                _c.DEFAULT_FLAG_CONFIDENCE_THRESHOLD,
                minimum=_c.MIN_FLAG_CONFIDENCE_THRESHOLD,
                maximum=_c.MAX_FLAG_CONFIDENCE_THRESHOLD,
            ),
        )
        object.__setattr__(
            self,
            "total_budget_ms",
            _as_int(
                self.total_budget_ms,
                _c.DEFAULT_TOTAL_BUDGET_MS,
                minimum=_c.MIN_TOTAL_BUDGET_MS,
                maximum=_c.MAX_TOTAL_BUDGET_MS,
            ),
        )
        object.__setattr__(
            self,
            "verifier_timeout_ms",
            _as_int(
                self.verifier_timeout_ms,
                _c.DEFAULT_VERIFIER_TIMEOUT_MS,
                minimum=_c.MIN_STAGE_TIMEOUT_MS,
                maximum=_c.MAX_STAGE_TIMEOUT_MS,
            ),
        )
        object.__setattr__(
            self,
            "reflector_timeout_ms",
            _as_int(
                self.reflector_timeout_ms,
                _c.DEFAULT_REFLECTOR_TIMEOUT_MS,
                minimum=_c.MIN_STAGE_TIMEOUT_MS,
                maximum=_c.MAX_STAGE_TIMEOUT_MS,
            ),
        )
        object.__setattr__(
            self,
            "async_reflector_timeout_ms",
            _as_int(
                self.async_reflector_timeout_ms,
                _c.DEFAULT_ASYNC_REFLECTOR_TIMEOUT_MS,
                minimum=_c.MIN_STAGE_TIMEOUT_MS,
                maximum=_c.MAX_STAGE_TIMEOUT_MS,
            ),
        )
        object.__setattr__(
            self,
            "memory_window_omega",
            _as_int(
                self.memory_window_omega,
                _c.DEFAULT_MEMORY_WINDOW_OMEGA,
                minimum=_c.MIN_MEMORY_WINDOW_OMEGA,
                maximum=_c.MAX_MEMORY_WINDOW_OMEGA,
            ),
        )
        object.__setattr__(
            self,
            "memory_ttl_hours",
            _as_int(
                self.memory_ttl_hours,
                _c.DEFAULT_MEMORY_TTL_HOURS,
                minimum=_c.MIN_MEMORY_TTL_HOURS,
                maximum=_c.MAX_MEMORY_TTL_HOURS,
            ),
        )
        object.__setattr__(
            self,
            "cross_session_memory",
            _as_bool(self.cross_session_memory, _c.DEFAULT_CROSS_SESSION_MEMORY),
        )
        object.__setattr__(
            self,
            "cli_stream_patch_style",
            _as_choice(self.cli_stream_patch_style, _c.DEFAULT_CLI_PATCH_STYLE, _c.CLI_PATCH_STYLES),
        )
        object.__setattr__(
            self,
            "kpi_log_interval_turns",
            _as_int(
                self.kpi_log_interval_turns,
                _c.DEFAULT_KPI_LOG_INTERVAL_TURNS,
                minimum=_c.MIN_KPI_LOG_INTERVAL_TURNS,
                maximum=_c.MAX_KPI_LOG_INTERVAL_TURNS,
            ),
        )
        object.__setattr__(
            self,
            "rolling_window",
            _as_int(
                self.rolling_window,
                _c.DEFAULT_ROLLING_WINDOW,
                minimum=_c.MIN_ROLLING_WINDOW,
                maximum=_c.MAX_ROLLING_WINDOW,
            ),
        )
        object.__setattr__(
            self,
            "evaluate_subagents",
            _as_bool(self.evaluate_subagents, _c.DEFAULT_EVALUATE_SUBAGENTS),
        )
        object.__setattr__(
            self,
            "correction_show_latency",
            _as_bool(self.correction_show_latency, _c.DEFAULT_CORRECTION_SHOW_LATENCY),
        )
        _tmpl = self.correction_followup_template
        object.__setattr__(
            self,
            "correction_followup_template",
            (
                _tmpl
                if isinstance(_tmpl, str) and _tmpl.strip() and "{body}" in _tmpl
                else _c.DEFAULT_CORRECTION_FOLLOWUP_TEMPLATE
            ),
        )
        object.__setattr__(
            self,
            "correction_followup_delay_ms",
            _as_int(
                self.correction_followup_delay_ms,
                _c.DEFAULT_CORRECTION_FOLLOWUP_DELAY_MS,
                minimum=_c.MIN_CORRECTION_FOLLOWUP_DELAY_MS,
                maximum=_c.MAX_CORRECTION_FOLLOWUP_DELAY_MS,
            ),
        )
        object.__setattr__(
            self,
            "correction_scope",
            _as_choice(self.correction_scope, _c.DEFAULT_CORRECTION_SCOPE, _c.CORRECTION_SCOPES),
        )
        object.__setattr__(
            self,
            "async_edit_max_age_ms",
            _as_int(
                self.async_edit_max_age_ms,
                _c.DEFAULT_ASYNC_EDIT_MAX_AGE_MS,
                minimum=_c.MIN_ASYNC_EDIT_MAX_AGE_MS,
                maximum=_c.MAX_ASYNC_EDIT_MAX_AGE_MS,
            ),
        )

    @classmethod
    def from_ctx(cls, ctx: Any) -> ReflexionConfig:
        """Build a clamped ``ReflexionConfig`` from a Hermes ``PluginContext`` or mapping."""
        return cls(
            stream_mode=_read_ctx_setting(ctx, "stream_mode", _c.DEFAULT_STREAM_MODE),
            correction_show_latency=_read_ctx_setting(
                ctx, "correction_show_latency", _c.DEFAULT_CORRECTION_SHOW_LATENCY
            ),
            correction_followup_template=_read_ctx_setting(
                ctx, "correction_followup_template", _c.DEFAULT_CORRECTION_FOLLOWUP_TEMPLATE
            ),
            correction_followup_delay_ms=_read_ctx_setting(
                ctx, "correction_followup_delay_ms", _c.DEFAULT_CORRECTION_FOLLOWUP_DELAY_MS
            ),
            correction_scope=_read_ctx_setting(ctx, "correction_scope", _c.DEFAULT_CORRECTION_SCOPE),
            async_edit_max_age_ms=_read_ctx_setting(
                ctx, "async_edit_max_age_ms", _c.DEFAULT_ASYNC_EDIT_MAX_AGE_MS
            ),
            enable_llm_verifier=_read_ctx_setting(
                ctx, "enable_llm_verifier", _c.DEFAULT_ENABLE_LLM_VERIFIER
            ),
            enable_in_turn_pre_verify=_read_ctx_setting(
                ctx, "enable_in_turn_pre_verify", _c.DEFAULT_ENABLE_IN_TURN_PRE_VERIFY
            ),
            max_reflexion_iterations=_read_ctx_setting(
                ctx, "max_reflexion_iterations", _c.DEFAULT_MAX_REFLEXION_ITERATIONS
            ),
            min_tool_calls_for_llm=_read_ctx_setting(
                ctx, "min_tool_calls_for_llm", _c.DEFAULT_MIN_TOOL_CALLS_FOR_LLM
            ),
            verify_toolless_turns=_read_ctx_setting(
                ctx, "verify_toolless_turns", _c.DEFAULT_VERIFY_TOOLLESS_TURNS
            ),
            verify_turn_grounding=_read_ctx_setting(
                ctx, "verify_turn_grounding", _c.DEFAULT_VERIFY_TURN_GROUNDING
            ),
            prior_tool_grounding_turns=_read_ctx_setting(
                ctx, "prior_tool_grounding_turns", _c.DEFAULT_PRIOR_TOOL_GROUNDING_TURNS
            ),
            flag_confidence_threshold=_read_ctx_setting(
                ctx, "flag_confidence_threshold", _c.DEFAULT_FLAG_CONFIDENCE_THRESHOLD
            ),
            total_budget_ms=_read_ctx_setting(ctx, "total_budget_ms", _c.DEFAULT_TOTAL_BUDGET_MS),
            verifier_timeout_ms=_read_ctx_setting(
                ctx, "verifier_timeout_ms", _c.DEFAULT_VERIFIER_TIMEOUT_MS
            ),
            reflector_timeout_ms=_read_ctx_setting(
                ctx, "reflector_timeout_ms", _c.DEFAULT_REFLECTOR_TIMEOUT_MS
            ),
            async_reflector_timeout_ms=_read_ctx_setting(
                ctx, "async_reflector_timeout_ms", _c.DEFAULT_ASYNC_REFLECTOR_TIMEOUT_MS
            ),
            memory_window_omega=_read_ctx_setting(
                ctx, "memory_window_omega", _c.DEFAULT_MEMORY_WINDOW_OMEGA
            ),
            memory_ttl_hours=_read_ctx_setting(ctx, "memory_ttl_hours", _c.DEFAULT_MEMORY_TTL_HOURS),
            cross_session_memory=_read_ctx_setting(
                ctx, "cross_session_memory", _c.DEFAULT_CROSS_SESSION_MEMORY
            ),
            cli_stream_patch_style=_read_ctx_setting(
                ctx, "cli_stream_patch_style", _c.DEFAULT_CLI_PATCH_STYLE
            ),
            kpi_log_interval_turns=_read_ctx_setting(
                ctx, "kpi_log_interval_turns", _c.DEFAULT_KPI_LOG_INTERVAL_TURNS
            ),
            rolling_window=_read_ctx_setting(ctx, "rolling_window", _c.DEFAULT_ROLLING_WINDOW),
            evaluate_subagents=_read_ctx_setting(
                ctx, "evaluate_subagents", _c.DEFAULT_EVALUATE_SUBAGENTS
            ),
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
        hook_cap_ms = max(_c.MIN_TOTAL_BUDGET_MS, int(timeout_val * 500))
        return min(self.total_budget_ms, hook_cap_ms)


def resolve_hook_callback_timeout(raw_cfg: Mapping[str, Any] | None = None) -> float:
    """Resolve ``plugins.hook_callback_timeout`` (fallback 30.0s, preserving ``<= 0.0`` disabled mode)."""
    cfg_map: Mapping[str, Any]
    if raw_cfg is None:
        cfg_map = _load_readonly_host_config()
    elif isinstance(raw_cfg, Mapping):
        cfg_map = raw_cfg
    else:
        return _c.DEFAULT_HOOK_CALLBACK_TIMEOUT_SECONDS

    plugins_cfg = cfg_map.get("plugins")
    if not isinstance(plugins_cfg, Mapping):
        return _c.DEFAULT_HOOK_CALLBACK_TIMEOUT_SECONDS
    raw_val = plugins_cfg.get("hook_callback_timeout")
    if raw_val is None or isinstance(raw_val, bool):
        return _c.DEFAULT_HOOK_CALLBACK_TIMEOUT_SECONDS
    try:
        timeout = float(raw_val)
    except (TypeError, ValueError, OverflowError):
        return _c.DEFAULT_HOOK_CALLBACK_TIMEOUT_SECONDS
    if not math.isfinite(timeout):
        return _c.DEFAULT_HOOK_CALLBACK_TIMEOUT_SECONDS
    if timeout <= 0.0:
        return timeout
    if timeout > _c.MAX_HOOK_CALLBACK_TIMEOUT_SECONDS:
        return _c.MAX_HOOK_CALLBACK_TIMEOUT_SECONDS
    return timeout


def _normalize_transport_token(value: Any) -> str:
    """Mirror ``gateway.config._normalize_transport_token`` (YAML 1.1 ``off`` -> ``False`` -> ``"off"``)."""
    if value is None:
        return "auto"
    if isinstance(value, bool):
        return "auto" if value else "off"
    return str(value).strip().lower() or "auto"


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
    coerced_override = None if plat_override is None else _as_bool(plat_override, bool(plat_override))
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

        plat_override: bool | None = None
        if plat:
            display_cfg = cfg_map.get("display")
            platforms_cfg = display_cfg.get("platforms") if isinstance(display_cfg, Mapping) else None
            plat_cfg = platforms_cfg.get(plat) if isinstance(platforms_cfg, Mapping) else None
            if isinstance(plat_cfg, Mapping) and "streaming" in plat_cfg:
                raw_plat_stream = plat_cfg.get("streaming")
                plat_override = (
                    None
                    if raw_plat_stream is None
                    else _as_bool(raw_plat_stream, bool(raw_plat_stream))
                )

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

    def __init__(self, ttl_seconds: float = _c.CONFIG_CACHE_TTL_SECONDS) -> None:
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

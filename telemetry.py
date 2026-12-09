"""Closed 8-state KPI telemetry store, rolling latency stats, and zero-PII logger.

Enforces three core invariants across all execution, retry, timeout, error, and abort paths:
  1. Closed 5-equation KPI partition algebra (``verify_kpi_partition``).
  2. Strict non-nested cross-process file locking (``telemetry.jsonl`` appended & released
     first; ``kpi_snapshot.json`` read-modify-written & released second; logs emitted last).
  3. ``warn``-default zero-PII structured logging (static enum codes, platform slugs,
     integer counters, and millisecond floats only — never user text, URLs, paths, raw
     session IDs, or raw exception strings).
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import math
import os
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

try:
    from . import constants as _constants
    from .storage import (
        append_jsonl_rotating,
        atomic_write_json,
        path_lock,
        read_json_safe,
        read_jsonl_tail,
    )
except ImportError:
    import constants as _constants  # type: ignore[no-redef]
    from storage import (  # type: ignore[no-redef]
        append_jsonl_rotating,
        atomic_write_json,
        path_lock,
        read_json_safe,
        read_jsonl_tail,
    )

DEFAULT_KPI_LOG_INTERVAL_TURNS = _constants.DEFAULT_KPI_LOG_INTERVAL_TURNS
DEFAULT_ROLLING_WINDOW = _constants.DEFAULT_ROLLING_WINDOW
ERROR_OUTCOMES = _constants.ERROR_OUTCOMES
EVALUATED_OUTCOMES = _constants.EVALUATED_OUTCOMES
FLAGGED_OUTCOMES = _constants.FLAGGED_OUTCOMES
LOGGER_NAME = _constants.LOGGER_NAME
MAX_ROLLING_WINDOW = _constants.MAX_ROLLING_WINDOW
MAX_SNAPSHOT_LATENCY_SAMPLES = _constants.MAX_SNAPSHOT_LATENCY_SAMPLES
MAX_TELEMETRY_BYTES = _constants.MAX_TELEMETRY_BYTES
OUTCOME_CLEAN = _constants.OUTCOME_CLEAN
OUTCOME_PATCHED = _constants.OUTCOME_PATCHED
OUTCOME_REFLECTOR_ERROR = _constants.OUTCOME_REFLECTOR_ERROR
OUTCOME_REFLECTOR_TIMEOUT = _constants.OUTCOME_REFLECTOR_TIMEOUT
OUTCOME_REJECTED = _constants.OUTCOME_REJECTED
OUTCOME_SKIPPED = _constants.OUTCOME_SKIPPED
OUTCOME_VERIFIER_ERROR = _constants.OUTCOME_VERIFIER_ERROR
OUTCOME_VERIFIER_TIMEOUT = _constants.OUTCOME_VERIFIER_TIMEOUT
STORE_FILE_MODE = _constants.STORE_FILE_MODE
TIMEOUT_OUTCOMES = _constants.TIMEOUT_OUTCOMES


# ---------------------------------------------------------------------------
# KPI partition schema & static-token sanitizers
# ---------------------------------------------------------------------------
KPI_SNAPSHOT_REBUILT_CODE: Final[str] = "KPI_SNAPSHOT_REBUILT"

KPI_KEYS: tuple[str, ...] = (
    "turns_seen",
    "skipped",
    "evaluated",
    "clean",
    "flagged",
    "patched",
    "reflected_only",
    "rejected",
    "verifier_timeout",
    "verifier_error",
    "reflector_timeout",
    "reflector_error",
    "timeouts",
    "errors",
)

ALL_VALID_OUTCOMES: frozenset[str] = frozenset((OUTCOME_SKIPPED, *EVALUATED_OUTCOMES))
ACTIONABLE_WARN_OUTCOMES: frozenset[str] = frozenset(
    (
        OUTCOME_PATCHED,
        OUTCOME_REJECTED,
        OUTCOME_VERIFIER_TIMEOUT,
        OUTCOME_REFLECTOR_TIMEOUT,
        OUTCOME_VERIFIER_ERROR,
        OUTCOME_REFLECTOR_ERROR,
    )
)

_PLATFORM_CLEAN_RE = re.compile(r"[^a-z0-9_.-]")
_CODE_CLEAN_RE = re.compile(r"[^A-Z0-9_]")
_STATIC_TOKEN_CLEAN_RE = re.compile(r"[^A-Za-z0-9_.:-]")
_HEX_CLEAN_RE = re.compile(r"[^0-9a-fA-F]")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _zero_kpis() -> dict[str, int]:
    return dict.fromkeys(KPI_KEYS, 0)


def _empty_platform_meta() -> dict[str, Any]:
    return {
        "by_reason_code": {},
        "skip_reasons": {},
        "aux_tokens_total": 0,
        "aux_stage_timeouts_total": 0,
        "pre_verify_nudges_total": 0,
    }


def _is_nonneg_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _safe_ms(val: Any) -> float:
    if isinstance(val, bool) or val is None:
        return 0.0
    try:
        num = float(val)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(num) or num < 0.0:
        return 0.0
    return round(num, 2)


def _safe_nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        num = int(val)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, num)


def _sanitize_platform(platform: str | None) -> str:
    cleaned = _PLATFORM_CLEAN_RE.sub("", (platform or "").strip().lower())[:32]
    return cleaned or "unknown"


def _sanitize_codes(codes: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in codes or ():
        cleaned = _CODE_CLEAN_RE.sub("", str(raw or "").strip().upper())[:64]
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out)


def _sanitize_static_token(val: Any, *, max_len: int = 48) -> str:
    if isinstance(val, BaseException):
        return type(val).__name__[:max_len]
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return f"{_safe_ms(val):.2f}"
    cleaned = _STATIC_TOKEN_CLEAN_RE.sub("_", str(val or "").strip())[:max_len]
    return cleaned or "none"


def _parse_code_counter_map(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, Mapping):
        return None
    out: dict[str, int] = {}
    for rkey, rval in raw.items():
        if not _is_nonneg_int(rval):
            return None
        cleaned = _CODE_CLEAN_RE.sub("", str(rkey or "").strip().upper())[:64]
        if cleaned and rval > 0:
            out[cleaned] = out.get(cleaned, 0) + int(rval)
    return out


@dataclass(frozen=True)
class TurnSettlement:
    """Immutable per-turn settlement payload committed once via ``TelemetryManager``."""

    outcome: str
    platform: str
    reason_codes: tuple[str, ...] = ()
    tier1_ms: float = 0.0
    verifier_ms: float = 0.0
    iter_ms: tuple[float, ...] = ()
    total_ms: float = 0.0
    evidence_items: int = 0
    aux_tokens: int = 0
    aux_stage_timeouts: int = 0
    pre_verify_nudged: bool = False
    turn_ref: str = ""


def hash_turn_ref(turn_id: str, salt: str) -> str:
    """Return an 8-hex salted SHA-256 correlation prefix (or ``""`` when ``turn_id`` is empty)."""
    clean_turn = (turn_id or "").strip()
    if not clean_turn:
        return ""
    payload = f"{salt}:{clean_turn}".encode("utf-8", errors="replace")
    return hashlib.sha256(payload).hexdigest()[:8]


def verify_kpi_partition(kpis: Mapping[str, int]) -> bool:
    """Verify all 5 closed partition equations of the 8-state KPI algebra (Plan §6.1)."""
    if not isinstance(kpis, Mapping):
        return False
    vals: dict[str, int] = {}
    for key in KPI_KEYS:
        raw = kpis.get(key)
        if not _is_nonneg_int(raw):
            return False
        vals[key] = int(raw)

    return (
        vals["turns_seen"] == vals["skipped"] + vals["evaluated"]
        and vals["evaluated"]
        == vals["clean"] + vals["flagged"] + vals["verifier_timeout"] + vals["verifier_error"]
        and vals["flagged"]
        == (
            vals["patched"]
            + vals["reflected_only"]
            + vals["rejected"]
            + vals["reflector_timeout"]
            + vals["reflector_error"]
        )
        and vals["timeouts"] == vals["verifier_timeout"] + vals["reflector_timeout"]
        and vals["errors"] == vals["verifier_error"] + vals["reflector_error"]
    )


def _apply_outcome_to_kpis(kpis: dict[str, int], outcome: str) -> None:
    if outcome not in ALL_VALID_OUTCOMES:
        raise ValueError(f"Invalid turn settlement outcome: {outcome!r}")
    kpis["turns_seen"] += 1
    if outcome == OUTCOME_SKIPPED:
        kpis["skipped"] += 1
        return

    kpis["evaluated"] += 1
    if outcome == OUTCOME_CLEAN:
        kpis["clean"] += 1
    elif outcome == OUTCOME_VERIFIER_TIMEOUT:
        kpis["verifier_timeout"] += 1
        kpis["timeouts"] += 1
    elif outcome == OUTCOME_VERIFIER_ERROR:
        kpis["verifier_error"] += 1
        kpis["errors"] += 1
    elif outcome in FLAGGED_OUTCOMES:
        kpis["flagged"] += 1
        kpis[outcome] += 1
        if outcome in TIMEOUT_OUTCOMES:
            kpis["timeouts"] += 1
        elif outcome in ERROR_OUTCOMES:
            kpis["errors"] += 1


def _percentile(sorted_vals: list[float], quantile: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    pos = (len(sorted_vals) - 1) * quantile
    lo = math.floor(pos)
    hi = math.ceil(pos)
    frac = pos - lo
    return round(sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo]), 2)


def _compute_series_stats(values: list[float]) -> dict[str, Any]:
    clean = sorted(_safe_ms(v) for v in values)
    if not clean:
        return {"count": 0, "mean": 0.0, "p50": 0.0, "p95": 0.0, "max": 0.0}
    return {
        "count": len(clean),
        "mean": round(sum(clean) / len(clean), 2),
        "p50": _percentile(clean, 0.50),
        "p95": _percentile(clean, 0.95),
        "max": round(clean[-1], 2),
    }


def _compute_rates(kpis: Mapping[str, int]) -> dict[str, float | None]:
    turns_seen = kpis.get("turns_seen", 0)
    evaluated = kpis.get("evaluated", 0)
    flagged = kpis.get("flagged", 0)
    return {
        "skip_rate": round(kpis.get("skipped", 0) / turns_seen, 4) if turns_seen > 0 else None,
        "clean_rate": round(kpis.get("clean", 0) / evaluated, 4) if evaluated > 0 else None,
        "flag_rate": round(flagged / evaluated, 4) if evaluated > 0 else None,
        "patch_rate_of_flagged": (
            round(kpis.get("patched", 0) / flagged, 4) if flagged > 0 else None
        ),
        "timeout_rate": round(kpis.get("timeouts", 0) / evaluated, 4) if evaluated > 0 else None,
        "error_rate": round(kpis.get("errors", 0) / evaluated, 4) if evaluated > 0 else None,
    }


def _fmt_ms_list(values: tuple[float, ...] | list[float]) -> str:
    return "[" + ",".join(f"{_safe_ms(v):.2f}" for v in values) + "]"


def _fmt_kpi_compact(kpis: Mapping[str, int]) -> str:
    return (
        "{"
        f"evaluated:{kpis['evaluated']},"
        f"flagged:{kpis['flagged']},"
        f"patched:{kpis['patched']},"
        f"reflected_only:{kpis['reflected_only']},"
        f"rejected:{kpis['rejected']},"
        f"timeouts:{kpis['timeouts']},"
        f"errors:{kpis['errors']}"
        "}"
    )


def _fmt_kpi_rollup(kpis: Mapping[str, int]) -> str:
    return (
        "{"
        f"evaluated:{kpis['evaluated']},"
        f"clean:{kpis['clean']},"
        f"flagged:{kpis['flagged']},"
        f"patched:{kpis['patched']},"
        f"reflected_only:{kpis['reflected_only']},"
        f"rejected:{kpis['rejected']},"
        f"timeouts:{kpis['timeouts']},"
        f"errors:{kpis['errors']},"
        f"skipped:{kpis['skipped']}"
        "}"
    )


def _fmt_latency_compact(latency_ms: Mapping[str, Any]) -> str:
    tot = latency_ms["total_ms"]
    it = latency_ms["iter_ms"]
    return (
        "{"
        f"mean:{tot['mean']:.2f},"
        f"p50:{tot['p50']:.2f},"
        f"p95:{tot['p95']:.2f},"
        f"max:{tot['max']:.2f},"
        f"mean_iter:{it['mean']:.2f}"
        "}"
    )


class TelemetryManager:
    """Non-nested cross-process telemetry & KPI snapshot manager."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.telemetry_path = self.data_dir / "telemetry.jsonl"
        self.snapshot_path = self.data_dir / "kpi_snapshot.json"
        self._warned_once_keys: set[str] = set()
        self._warned_once_lock = threading.Lock()

    @staticmethod
    def _empty_snapshot() -> dict[str, Any]:
        return {
            "version": 1,
            "updated_at": _now_iso(),
            "kpis": _zero_kpis(),
            "by_platform": {},
            "by_platform_meta": {},
            "by_reason_code": {},
            "skip_reasons": {},
            "aux_tokens_total": 0,
            "aux_stage_timeouts_total": 0,
            "pre_verify_nudges_total": 0,
            "recent_timings": [],
        }

    @classmethod
    def _parse_valid_snapshot(cls, raw: Any) -> dict[str, Any] | None:
        """Strictly validate a persisted v1 snapshot; returns ``None`` if malformed or corrupt."""
        if not isinstance(raw, dict):
            return None
        raw_kpis = raw.get("kpis")
        if not isinstance(raw_kpis, Mapping) or not verify_kpi_partition(raw_kpis):
            return None
        candidate_kpis = {key: int(raw_kpis[key]) for key in KPI_KEYS}

        raw_plat = raw.get("by_platform", {})
        if not isinstance(raw_plat, Mapping):
            return None
        by_platform: dict[str, dict[str, int]] = {}
        for pkey, pval in raw_plat.items():
            if not isinstance(pkey, str) or not pkey.strip() or not isinstance(pval, Mapping):
                return None
            if not verify_kpi_partition(pval):
                return None
            norm_p = _sanitize_platform(pkey)
            if norm_p in by_platform:
                return None
            by_platform[norm_p] = {key: int(pval[key]) for key in KPI_KEYS}

        if candidate_kpis["turns_seen"] > 0 and not by_platform:
            return None
        if by_platform and sum(p["turns_seen"] for p in by_platform.values()) != candidate_kpis["turns_seen"]:
            return None

        by_reason_code = _parse_code_counter_map(raw.get("by_reason_code", {}))
        skip_reasons = _parse_code_counter_map(raw.get("skip_reasons", {}))
        if by_reason_code is None or skip_reasons is None:
            return None

        aux_tokens_total = raw.get("aux_tokens_total", 0)
        aux_stage_timeouts_total = raw.get("aux_stage_timeouts_total", 0)
        pre_verify_nudges_total = raw.get("pre_verify_nudges_total", 0)
        if (
            not _is_nonneg_int(aux_tokens_total)
            or not _is_nonneg_int(aux_stage_timeouts_total)
            or not _is_nonneg_int(pre_verify_nudges_total)
        ):
            return None

        by_platform_meta: dict[str, dict[str, Any]] = {}
        if "by_platform_meta" in raw:
            raw_meta = raw["by_platform_meta"]
            if not isinstance(raw_meta, Mapping):
                return None
            for pkey, mval in raw_meta.items():
                if not isinstance(pkey, str) or not pkey.strip() or not isinstance(mval, Mapping):
                    return None
                p_reasons = _parse_code_counter_map(mval.get("by_reason_code", {}))
                p_skips = _parse_code_counter_map(mval.get("skip_reasons", {}))
                p_tokens = mval.get("aux_tokens_total", 0)
                p_timeouts = mval.get("aux_stage_timeouts_total", 0)
                p_nudges = mval.get("pre_verify_nudges_total", 0)
                if (
                    p_reasons is None
                    or p_skips is None
                    or not _is_nonneg_int(p_tokens)
                    or not _is_nonneg_int(p_timeouts)
                    or not _is_nonneg_int(p_nudges)
                ):
                    return None
                norm_p = _sanitize_platform(pkey)
                if norm_p in by_platform_meta:
                    return None
                by_platform_meta[norm_p] = {
                    "by_reason_code": p_reasons,
                    "skip_reasons": p_skips,
                    "aux_tokens_total": int(p_tokens),
                    "aux_stage_timeouts_total": int(p_timeouts),
                    "pre_verify_nudges_total": int(p_nudges),
                }

        raw_timings = raw.get("recent_timings", [])
        if not isinstance(raw_timings, list):
            return None
        recent_timings: list[dict[str, Any]] = []
        for item in raw_timings[-MAX_SNAPSHOT_LATENCY_SAMPLES:]:
            if not isinstance(item, Mapping):
                return None
            outcome = str(item.get("outcome") or "")
            if outcome not in EVALUATED_OUTCOMES:
                continue
            raw_iters = item.get("iter_ms")
            iters = (
                [_safe_ms(x) for x in raw_iters]
                if isinstance(raw_iters, (list, tuple))
                else []
            )
            recent_timings.append(
                {
                    "outcome": outcome,
                    "platform": _sanitize_platform(str(item.get("platform") or "")),
                    "tier1_ms": _safe_ms(item.get("tier1_ms")),
                    "verifier_ms": _safe_ms(item.get("verifier_ms")),
                    "iter_ms": iters,
                    "total_ms": _safe_ms(item.get("total_ms")),
                }
            )

        updated_at = raw.get("updated_at")
        return {
            "version": 1,
            "updated_at": str(updated_at) if isinstance(updated_at, str) and updated_at else _now_iso(),
            "kpis": candidate_kpis,
            "by_platform": by_platform,
            "by_platform_meta": by_platform_meta,
            "by_reason_code": by_reason_code,
            "skip_reasons": skip_reasons,
            "aux_tokens_total": int(aux_tokens_total),
            "aux_stage_timeouts_total": int(aux_stage_timeouts_total),
            "pre_verify_nudges_total": int(pre_verify_nudges_total),
            "recent_timings": recent_timings,
        }

    @classmethod
    def _normalize_snapshot(cls, raw: Any) -> dict[str, Any]:
        return cls._parse_valid_snapshot(raw) or cls._empty_snapshot()

    def _has_telemetry_history(self) -> bool:
        rotated = self.telemetry_path.with_name(f"{self.telemetry_path.name}.1")
        return self.telemetry_path.is_file() or rotated.is_file()

    def _quarantine_corrupt_snapshot_unlocked(self) -> None:
        if not self.snapshot_path.exists() or self.snapshot_path.is_symlink():
            return
        quarantine_path = self.snapshot_path.with_name("kpi_snapshot.corrupt.json")
        if quarantine_path.is_symlink():
            return
        with contextlib.suppress(OSError):
            os.replace(self.snapshot_path, quarantine_path)
            os.chmod(quarantine_path, STORE_FILE_MODE)

    @staticmethod
    def _apply_event_to_snapshot(snap: dict[str, Any], ev: Mapping[str, Any]) -> None:
        outcome = str(ev.get("outcome") or "").strip()
        if outcome not in ALL_VALID_OUTCOMES:
            return
        platform = _sanitize_platform(str(ev.get("platform") or ""))
        raw_codes = ev.get("codes")
        codes = _sanitize_codes(list(raw_codes) if isinstance(raw_codes, (list, tuple)) else ())
        tier1_ms = _safe_ms(ev.get("tier1_ms"))
        verifier_ms = _safe_ms(ev.get("verifier_ms"))
        raw_iters = ev.get("iter_ms")
        iter_ms = [_safe_ms(v) for v in raw_iters] if isinstance(raw_iters, (list, tuple)) else []
        total_ms = _safe_ms(ev.get("total_ms"))
        aux_tokens = _safe_nonneg_int(ev.get("aux_tokens"))
        aux_stage_timeouts = _safe_nonneg_int(ev.get("aux_stage_timeouts"))
        pre_verify_nudged = bool(ev.get("pre_verify_nudged"))

        # Track per-platform meta whenever the platform starts fresh or already has meta,
        # avoiding partial post-upgrade counts on legacy v1 snapshots that lacked by_platform_meta.
        track_plat_meta = (platform not in snap["by_platform"]) or (platform in snap["by_platform_meta"])

        _apply_outcome_to_kpis(snap["kpis"], outcome)
        plat_kpis = snap["by_platform"].get(platform)
        if plat_kpis is None:
            plat_kpis = _zero_kpis()
            snap["by_platform"][platform] = plat_kpis
        _apply_outcome_to_kpis(plat_kpis, outcome)

        plat_meta: dict[str, Any] | None = None
        if track_plat_meta:
            plat_meta = snap["by_platform_meta"].get(platform)
            if plat_meta is None:
                plat_meta = _empty_platform_meta()
                snap["by_platform_meta"][platform] = plat_meta

        if outcome == OUTCOME_SKIPPED:
            for code in codes or ("SKIP_UNSPECIFIED",):
                snap["skip_reasons"][code] = snap["skip_reasons"].get(code, 0) + 1
                if plat_meta is not None:
                    plat_meta["skip_reasons"][code] = plat_meta["skip_reasons"].get(code, 0) + 1
        else:
            for code in codes:
                snap["by_reason_code"][code] = snap["by_reason_code"].get(code, 0) + 1
                if plat_meta is not None:
                    plat_meta["by_reason_code"][code] = plat_meta["by_reason_code"].get(code, 0) + 1
            snap["recent_timings"].append(
                {
                    "outcome": outcome,
                    "platform": platform,
                    "tier1_ms": tier1_ms,
                    "verifier_ms": verifier_ms,
                    "iter_ms": iter_ms,
                    "total_ms": total_ms,
                }
            )
            if len(snap["recent_timings"]) > MAX_SNAPSHOT_LATENCY_SAMPLES:
                snap["recent_timings"] = snap["recent_timings"][-MAX_SNAPSHOT_LATENCY_SAMPLES:]

        snap["aux_tokens_total"] += aux_tokens
        snap["aux_stage_timeouts_total"] += aux_stage_timeouts
        if pre_verify_nudged:
            snap["pre_verify_nudges_total"] += 1

        if plat_meta is not None:
            plat_meta["aux_tokens_total"] += aux_tokens
            plat_meta["aux_stage_timeouts_total"] += aux_stage_timeouts
            if pre_verify_nudged:
                plat_meta["pre_verify_nudges_total"] += 1

        ev_ts = ev.get("ts")
        if isinstance(ev_ts, str) and ev_ts:
            snap["updated_at"] = ev_ts

    @classmethod
    def _build_snapshot_from_events(cls, raw_events: list[dict[str, Any]]) -> dict[str, Any]:
        snap = cls._empty_snapshot()
        for ev in raw_events:
            if (
                isinstance(ev, Mapping)
                and ev.get("event") == "turn_settled"
                and ev.get("outcome") in ALL_VALID_OUTCOMES
            ):
                cls._apply_event_to_snapshot(snap, ev)
        snap["updated_at"] = _now_iso()
        return snap

    def _rebuild_and_persist_snapshot(self) -> tuple[dict[str, Any], bool]:
        """Replay ``telemetry.jsonl`` (+ ``.1``) outside ``snapshot_path`` lock (P2-B) and persist."""
        raw_events = read_jsonl_tail(
            self.telemetry_path,
            limit=None,
            include_rotated=True,
        )
        rebuilt = self._build_snapshot_from_events(raw_events)

        with path_lock(self.snapshot_path):
            if self.snapshot_path.is_file():
                current_valid = self._parse_valid_snapshot(read_json_safe(self.snapshot_path, None))
                if (
                    current_valid is not None
                    and current_valid["kpis"]["turns_seen"] >= rebuilt["kpis"]["turns_seen"]
                ):
                    return current_valid, False
            if self.snapshot_path.exists():
                self._quarantine_corrupt_snapshot_unlocked()
            atomic_write_json(self.snapshot_path, rebuilt)
            return rebuilt, True

    def _emit_snapshot_rebuilt_warning(self) -> None:
        self.log_warning_once(
            key="snapshot_rebuilt",
            event="telemetry_snapshot_rebuilt",
            code=KPI_SNAPSHOT_REBUILT_CODE,
        )

    def commit_settlement(
        self,
        settlement: TurnSettlement,
        *,
        kpi_log_interval_turns: int = DEFAULT_KPI_LOG_INTERVAL_TURNS,
        rolling_window: int = DEFAULT_ROLLING_WINDOW,
    ) -> dict[str, Any]:
        """Atomically persist turn settlement event & delta KPI snapshot under non-nested locks."""
        outcome = str(settlement.outcome or "").strip()
        if outcome not in ALL_VALID_OUTCOMES:
            raise ValueError(f"Unknown turn settlement outcome: {outcome!r}")

        platform = _sanitize_platform(settlement.platform)
        codes = _sanitize_codes(settlement.reason_codes)
        tier1_ms = _safe_ms(settlement.tier1_ms)
        verifier_ms = _safe_ms(settlement.verifier_ms)
        iter_ms = tuple(_safe_ms(v) for v in (settlement.iter_ms or ()))
        total_ms = _safe_ms(settlement.total_ms)
        evidence_items = _safe_nonneg_int(settlement.evidence_items)
        aux_tokens = _safe_nonneg_int(settlement.aux_tokens)
        aux_stage_timeouts = _safe_nonneg_int(settlement.aux_stage_timeouts)
        pre_verify_nudged = bool(settlement.pre_verify_nudged)
        turn_ref = _HEX_CLEAN_RE.sub("", (settlement.turn_ref or "").lower())[:16]

        had_prior_telemetry = self._has_telemetry_history()

        # Step 1: Acquire & release path_lock(telemetry.jsonl) inside append_jsonl_rotating.
        event_record: dict[str, Any] = {
            "ts": _now_iso(),
            "event": "turn_settled",
            "outcome": outcome,
            "platform": platform,
            "codes": list(codes),
            "iters": len(iter_ms),
            "tier1_ms": tier1_ms,
            "verifier_ms": verifier_ms,
            "iter_ms": list(iter_ms),
            "total_ms": total_ms,
            "evidence_items": evidence_items,
            "aux_tokens": aux_tokens,
            "aux_stage_timeouts": aux_stage_timeouts,
            "pre_verify_nudged": pre_verify_nudged,
            "turn_ref": turn_ref,
        }
        append_jsonl_rotating(self.telemetry_path, event_record, max_bytes=MAX_TELEMETRY_BYTES)

        # Step 2: Acquire & release path_lock(kpi_snapshot.json) — strictly NON-NESTED (P2-B).
        needs_rebuild = False
        snap: dict[str, Any] | None = None
        with path_lock(self.snapshot_path):
            if self.snapshot_path.is_file():
                snap = self._parse_valid_snapshot(read_json_safe(self.snapshot_path, None))
                if snap is None:
                    needs_rebuild = True
            elif self.snapshot_path.exists() or had_prior_telemetry:
                needs_rebuild = True
            else:
                snap = self._empty_snapshot()

            if not needs_rebuild and snap is not None:
                self._apply_event_to_snapshot(snap, event_record)
                plat_kpis = snap["by_platform"][platform]
                if not verify_kpi_partition(snap["kpis"]) or not verify_kpi_partition(plat_kpis):
                    raise RuntimeError("KPI partition invariant violated after outcome increment")
                atomic_write_json(self.snapshot_path, snap)

        did_rebuild = False
        if needs_rebuild or snap is None:
            # event_record is already committed in telemetry.jsonl, so full replay includes it once.
            snap, did_rebuild = self._rebuild_and_persist_snapshot()

        # Step 3: Zero-PII structured logging (after all file locks are released).
        if did_rebuild:
            self._emit_snapshot_rebuilt_warning()

        log = logging.getLogger(LOGGER_NAME)
        kpis = snap["kpis"]
        codes_str = ",".join(codes) if codes else "NONE"
        iters_str = _fmt_ms_list(iter_ms)

        if outcome in ACTIONABLE_WARN_OUTCOMES:
            log.warning(
                "event=turn_reflexion outcome=%s platform=%s codes=%s iters=%d "
                "tier1_ms=%.2f verifier_ms=%.2f iter_ms=%s total_ms=%.2f kpis=%s",
                outcome,
                platform,
                codes_str,
                len(iter_ms),
                tier1_ms,
                verifier_ms,
                iters_str,
                total_ms,
                _fmt_kpi_compact(kpis),
            )
        else:
            log.debug(
                "event=turn_reflexion outcome=%s platform=%s codes=%s iters=%d "
                "tier1_ms=%.2f verifier_ms=%.2f iter_ms=%s total_ms=%.2f",
                outcome,
                platform,
                codes_str,
                len(iter_ms),
                tier1_ms,
                verifier_ms,
                iters_str,
                total_ms,
            )

        eff_window = min(MAX_ROLLING_WINDOW, max(1, int(rolling_window)))
        if (
            outcome != OUTCOME_SKIPPED
            and kpi_log_interval_turns > 0
            and kpis["evaluated"] > 0
            and kpis["evaluated"] % int(kpi_log_interval_turns) == 0
        ):
            window_samples = snap["recent_timings"][-eff_window:]
            latency_summary = self._compute_latency_from_samples(window_samples)
            log.info(
                "event=kpi_rollup window=%d kpis=%s latency_ms=%s",
                eff_window,
                _fmt_kpi_rollup(kpis),
                _fmt_latency_compact(latency_summary),
            )

        return snap

    @staticmethod
    def _compute_latency_from_samples(samples: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "sample_count": len(samples),
            "total_ms": _compute_series_stats([s.get("total_ms", 0.0) for s in samples]),
            "verifier_ms": _compute_series_stats([s.get("verifier_ms", 0.0) for s in samples]),
            "tier1_ms": _compute_series_stats([s.get("tier1_ms", 0.0) for s in samples]),
            "iter_ms": _compute_series_stats(
                [ms for s in samples for ms in (s.get("iter_ms") or ())]
            ),
        }

    def log_startup(self, *, version: str, stream_mode: str, hold_stream: bool) -> None:
        """Emit a single low-volume ``INFO`` plugin startup milestone."""
        log = logging.getLogger(LOGGER_NAME)
        log.info(
            "event=plugin_startup version=%s stream_mode=%s hold_stream=%s",
            _sanitize_static_token(version, max_len=24),
            _sanitize_static_token(stream_mode, max_len=24),
            "true" if hold_stream else "false",
        )

    def log_session_finalize_rollup(
        self,
        *,
        rolling_window: int = DEFAULT_ROLLING_WINDOW,
    ) -> None:
        """Emit a session-finalize ``INFO`` KPI rollup when at least one turn was evaluated."""
        snap = self.read_snapshot()
        kpis = snap["kpis"]
        if kpis.get("evaluated", 0) <= 0:
            return
        eff_window = min(MAX_ROLLING_WINDOW, max(1, int(rolling_window)))
        window_samples = snap["recent_timings"][-eff_window:]
        latency_summary = self._compute_latency_from_samples(window_samples)
        logging.getLogger(LOGGER_NAME).info(
            "event=session_finalize_rollup window=%d kpis=%s latency_ms=%s",
            eff_window,
            _fmt_kpi_rollup(kpis),
            _fmt_latency_compact(latency_summary),
        )

    def log_warning_once(
        self,
        key: str,
        event: str,
        code: str,
        **static_fields: Any,
    ) -> None:
        """Emit ``WARNING`` once per logical ``key`` (``DEBUG`` thereafter) with zero raw strings."""
        clean_key = str(key or "default")
        with self._warned_once_lock:
            first_time = clean_key not in self._warned_once_keys
            if first_time:
                self._warned_once_keys.add(clean_key)

        safe_event = _sanitize_static_token(event, max_len=48)
        safe_code = _CODE_CLEAN_RE.sub("", str(code or "").strip().upper())[:64] or "UNKNOWN"
        parts = [f"event={safe_event}", f"code={safe_code}"]
        for fkey in sorted(static_fields):
            safe_fkey = _PLATFORM_CLEAN_RE.sub("_", str(fkey).strip().lower())[:32]
            if safe_fkey:
                parts.append(f"{safe_fkey}={_sanitize_static_token(static_fields[fkey])}")
        msg = " ".join(parts)

        log = logging.getLogger(LOGGER_NAME)
        if first_time:
            log.warning("%s", msg)
        else:
            log.debug("%s", msg)

    def read_snapshot(self) -> dict[str, Any]:
        """Read ``kpi_snapshot.json`` safely under ``path_lock``, self-healing if missing/corrupt."""
        with path_lock(self.snapshot_path):
            if self.snapshot_path.is_file():
                valid = self._parse_valid_snapshot(read_json_safe(self.snapshot_path, None))
                if valid is not None:
                    return valid
            elif not self.snapshot_path.exists() and not self._has_telemetry_history():
                return self._empty_snapshot()

        rebuilt, did_rebuild = self._rebuild_and_persist_snapshot()
        if did_rebuild:
            self._emit_snapshot_rebuilt_warning()
        return rebuilt

    def compute_window_report(
        self,
        *,
        window: int = DEFAULT_ROLLING_WINDOW,
        platform_filter: str | None = None,
        platform: str | None = None,
    ) -> dict[str, Any]:
        """Compute cumulative & rolling-window KPIs plus p50/p95/max stage & iter latencies."""
        eff_window = min(MAX_ROLLING_WINDOW, max(1, int(window)))
        raw_plat_filter = platform_filter if platform_filter is not None else platform
        norm_platform = (
            _sanitize_platform(raw_plat_filter)
            if raw_plat_filter is not None and str(raw_plat_filter).strip()
            else None
        )

        # Sequential non-nested lock reads: snapshot first, JSONL tail second (P2-B).
        snap = self.read_snapshot()
        tail_scan_limit: int | None = (
            None
            if norm_platform is not None
            else max(eff_window * 8, MAX_SNAPSHOT_LATENCY_SAMPLES)
        )
        raw_events = read_jsonl_tail(
            self.telemetry_path,
            limit=tail_scan_limit,
            include_rotated=True,
        )

        settled_events = [
            ev
            for ev in raw_events
            if isinstance(ev, Mapping)
            and ev.get("event") == "turn_settled"
            and ev.get("outcome") in ALL_VALID_OUTCOMES
            and (
                norm_platform is None
                or _sanitize_platform(str(ev.get("platform") or "")) == norm_platform
            )
        ]

        replayed_all: dict[str, Any] | None = None
        if norm_platform is None:
            cumulative_kpis = dict(snap["kpis"])
            cumulative_reasons = dict(sorted(snap["by_reason_code"].items()))
            cumulative_skips = dict(sorted(snap["skip_reasons"].items()))
            aux_tokens_total = snap["aux_tokens_total"]
            aux_stage_timeouts_total = snap["aux_stage_timeouts_total"]
            pre_verify_nudges_total = snap["pre_verify_nudges_total"]
        else:
            cumulative_kpis = dict(snap["by_platform"].get(norm_platform, _zero_kpis()))
            plat_meta = snap["by_platform_meta"].get(norm_platform)
            if plat_meta is None and norm_platform in snap["by_platform"]:
                # Backward-compatible replay fallback for older v1 snapshots lacking by_platform_meta.
                replayed_all = self._build_snapshot_from_events(settled_events)
                plat_meta = replayed_all["by_platform_meta"].get(norm_platform)
            if plat_meta is not None:
                cumulative_reasons = dict(sorted(plat_meta["by_reason_code"].items()))
                cumulative_skips = dict(sorted(plat_meta["skip_reasons"].items()))
                aux_tokens_total = plat_meta["aux_tokens_total"]
                aux_stage_timeouts_total = plat_meta["aux_stage_timeouts_total"]
                pre_verify_nudges_total = plat_meta["pre_verify_nudges_total"]
            else:
                cumulative_reasons = {}
                cumulative_skips = {}
                aux_tokens_total = 0
                aux_stage_timeouts_total = 0
                pre_verify_nudges_total = 0

        # Rolling window KPIs across the last W settled turns matching platform_filter.
        window_snap = self._build_snapshot_from_events(settled_events[-eff_window:])
        window_kpis = window_snap["kpis"]
        window_reasons = window_snap["by_reason_code"]
        window_skips = window_snap["skip_reasons"]

        # Latency series over the last W evaluated turns matching platform_filter.
        snap_samples = [
            s
            for s in snap["recent_timings"]
            if norm_platform is None or s.get("platform") == norm_platform
        ]
        if len(snap_samples) >= eff_window or not settled_events:
            eval_samples = snap_samples[-eff_window:]
        else:
            if replayed_all is None:
                replayed_all = self._build_snapshot_from_events(settled_events)
            ev_evaluated = replayed_all["recent_timings"]
            eval_samples = (
                ev_evaluated[-eff_window:]
                if len(ev_evaluated) > len(snap_samples)
                else snap_samples[-eff_window:]
            )

        latency_ms = self._compute_latency_from_samples(eval_samples)

        return {
            "generated_at": _now_iso(),
            "updated_at": snap["updated_at"],
            "window": eff_window,
            "platform_filter": norm_platform,
            "partition_valid": (
                verify_kpi_partition(cumulative_kpis) and verify_kpi_partition(window_kpis)
            ),
            "cumulative_kpis": cumulative_kpis,
            "cumulative_rates": _compute_rates(cumulative_kpis),
            "window_kpis": window_kpis,
            "window_rates": _compute_rates(window_kpis),
            "latency_ms": latency_ms,
            "by_platform": dict(sorted(snap["by_platform"].items())),
            "by_reason_code": cumulative_reasons,
            "window_by_reason_code": dict(sorted(window_reasons.items())),
            "skip_reasons": cumulative_skips,
            "window_skip_reasons": dict(sorted(window_skips.items())),
            "aux_tokens_total": aux_tokens_total,
            "aux_stage_timeouts_total": aux_stage_timeouts_total,
            "pre_verify_nudges_total": pre_verify_nudges_total,
        }

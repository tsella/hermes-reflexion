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
import json
import logging
import math
import os
import re
import tempfile
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:
    from .constants import (
        DEFAULT_KPI_LOG_INTERVAL_TURNS,
        DEFAULT_ROLLING_WINDOW,
        ERROR_OUTCOMES,
        EVALUATED_OUTCOMES,
        FLAGGED_OUTCOMES,
        LOGGER_NAME,
        MAX_ROLLING_WINDOW,
        MAX_SNAPSHOT_LATENCY_SAMPLES,
        MAX_TELEMETRY_BYTES,
        OUTCOME_CLEAN,
        OUTCOME_PATCHED,
        OUTCOME_REFLECTED_ONLY,
        OUTCOME_REFLECTOR_ERROR,
        OUTCOME_REFLECTOR_TIMEOUT,
        OUTCOME_REJECTED,
        OUTCOME_SKIPPED,
        OUTCOME_VERIFIER_ERROR,
        OUTCOME_VERIFIER_TIMEOUT,
        TIMEOUT_OUTCOMES,
    )
except ImportError:
    try:
        from constants import (  # type: ignore[no-redef]
            DEFAULT_KPI_LOG_INTERVAL_TURNS,
            DEFAULT_ROLLING_WINDOW,
            ERROR_OUTCOMES,
            EVALUATED_OUTCOMES,
            FLAGGED_OUTCOMES,
            LOGGER_NAME,
            MAX_ROLLING_WINDOW,
            MAX_SNAPSHOT_LATENCY_SAMPLES,
            MAX_TELEMETRY_BYTES,
            OUTCOME_CLEAN,
            OUTCOME_PATCHED,
            OUTCOME_REFLECTED_ONLY,
            OUTCOME_REFLECTOR_ERROR,
            OUTCOME_REFLECTOR_TIMEOUT,
            OUTCOME_REJECTED,
            OUTCOME_SKIPPED,
            OUTCOME_VERIFIER_ERROR,
            OUTCOME_VERIFIER_TIMEOUT,
            TIMEOUT_OUTCOMES,
        )
    except ImportError:
        LOGGER_NAME = "hermes_reflexion"
        MAX_TELEMETRY_BYTES = 5 * 1024 * 1024
        MAX_SNAPSHOT_LATENCY_SAMPLES = 500
        DEFAULT_KPI_LOG_INTERVAL_TURNS = 25
        DEFAULT_ROLLING_WINDOW = 50
        MAX_ROLLING_WINDOW = 500
        OUTCOME_SKIPPED = "skipped"
        OUTCOME_CLEAN = "clean"
        OUTCOME_VERIFIER_TIMEOUT = "verifier_timeout"
        OUTCOME_VERIFIER_ERROR = "verifier_error"
        OUTCOME_PATCHED = "patched"
        OUTCOME_REFLECTED_ONLY = "reflected_only"
        OUTCOME_REJECTED = "rejected"
        OUTCOME_REFLECTOR_TIMEOUT = "reflector_timeout"
        OUTCOME_REFLECTOR_ERROR = "reflector_error"
        EVALUATED_OUTCOMES = (
            OUTCOME_CLEAN,
            OUTCOME_VERIFIER_TIMEOUT,
            OUTCOME_VERIFIER_ERROR,
            OUTCOME_PATCHED,
            OUTCOME_REFLECTED_ONLY,
            OUTCOME_REJECTED,
            OUTCOME_REFLECTOR_TIMEOUT,
            OUTCOME_REFLECTOR_ERROR,
        )
        FLAGGED_OUTCOMES = (
            OUTCOME_PATCHED,
            OUTCOME_REFLECTED_ONLY,
            OUTCOME_REJECTED,
            OUTCOME_REFLECTOR_TIMEOUT,
            OUTCOME_REFLECTOR_ERROR,
        )
        TIMEOUT_OUTCOMES = (OUTCOME_VERIFIER_TIMEOUT, OUTCOME_REFLECTOR_TIMEOUT)
        ERROR_OUTCOMES = (OUTCOME_VERIFIER_ERROR, OUTCOME_REFLECTOR_ERROR)


# ---------------------------------------------------------------------------
# Fallback storage primitives (used only if storage.py is not yet present)
# ---------------------------------------------------------------------------
_FALLBACK_LOCKS_GUARD = threading.Lock()
_FALLBACK_PATH_LOCKS: dict[str, threading.Lock] = {}
_FALLBACK_HELD = threading.local()


@contextlib.contextmanager
def _fallback_path_lock(target_path: Path) -> Iterator[None]:
    held: set[str] = getattr(_FALLBACK_HELD, "paths", None) or set()
    if held:
        raise RuntimeError("Nested path_lock acquisition is forbidden")
    target = Path(target_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(f".{target.name}.lock")
    key = str(lock_path.resolve())
    with _FALLBACK_LOCKS_GUARD:
        tlock = _FALLBACK_PATH_LOCKS.setdefault(key, threading.Lock())
    with tlock:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
            _FALLBACK_HELD.paths = {key}
            try:
                yield
            finally:
                _FALLBACK_HELD.paths = set()
                try:
                    if os.name == "nt":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            os.close(fd)


def _fallback_atomic_write_json(path: Path, payload: Any) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            fh.write(serialized)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _fallback_read_json_safe(path: Path, default: Any) -> Any:
    target = Path(path)
    if not target.exists():
        return default
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _fallback_append_jsonl_rotating(
    path: Path,
    record: Mapping[str, Any],
    *,
    max_bytes: int = MAX_TELEMETRY_BYTES,
) -> None:
    target = Path(path)
    line = json.dumps(dict(record), ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
    encoded = line.encode("utf-8")
    with _fallback_path_lock(target):
        if target.exists():
            try:
                if target.stat().st_size + len(encoded) > max(1024, int(max_bytes)):
                    rotated = target.with_name(f"{target.name}.1")
                    os.replace(target, rotated)
                    try:
                        os.chmod(rotated, 0o600)
                    except OSError:
                        pass
            except OSError:
                pass
        fd = os.open(str(target), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        try:
            os.write(fd, encoded)
            try:
                os.fsync(fd)
            except OSError:
                pass
        finally:
            os.close(fd)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass


def _fallback_read_jsonl_tail(
    path: Path,
    *,
    limit: int | None = None,
    include_rotated: bool = True,
) -> list[dict[str, Any]]:
    if limit is not None and limit <= 0:
        return []
    target = Path(path)
    candidates: list[Path] = []
    if include_rotated:
        rotated = target.with_name(f"{target.name}.1")
        if rotated.exists():
            candidates.append(rotated)
    if target.exists():
        candidates.append(target)
    if not candidates:
        return []
    records: list[dict[str, Any]] = []
    with _fallback_path_lock(target):
        for candidate in candidates:
            if not candidate.exists():
                continue
            try:
                lines = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for raw_line in lines:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    records.append(parsed)
    return records[-limit:] if limit is not None else records


try:
    from .storage import (
        append_jsonl_rotating,
        atomic_write_json,
        path_lock,
        read_json_safe,
        read_jsonl_tail,
    )
except ImportError:
    try:
        from storage import (  # type: ignore[no-redef]
            append_jsonl_rotating,
            atomic_write_json,
            path_lock,
            read_json_safe,
            read_jsonl_tail,
        )
    except ImportError:
        append_jsonl_rotating = _fallback_append_jsonl_rotating
        atomic_write_json = _fallback_atomic_write_json
        path_lock = _fallback_path_lock
        read_json_safe = _fallback_read_json_safe
        read_jsonl_tail = _fallback_read_jsonl_tail


# ---------------------------------------------------------------------------
# KPI partition schema & static-token sanitizers
# ---------------------------------------------------------------------------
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
    return {key: 0 for key in KPI_KEYS}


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
        if not isinstance(raw, int) or isinstance(raw, bool) or raw < 0:
            return False
        vals[key] = raw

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
            "by_reason_code": {},
            "skip_reasons": {},
            "aux_tokens_total": 0,
            "aux_stage_timeouts_total": 0,
            "pre_verify_nudges_total": 0,
            "recent_timings": [],
        }

    @classmethod
    def _normalize_snapshot(cls, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            return cls._empty_snapshot()
        raw_kpis = raw.get("kpis")
        if not isinstance(raw_kpis, Mapping):
            return cls._empty_snapshot()
        candidate_kpis = {key: _safe_nonneg_int(raw_kpis.get(key, 0)) for key in KPI_KEYS}
        if not verify_kpi_partition(candidate_kpis):
            return cls._empty_snapshot()

        by_platform: dict[str, dict[str, int]] = {}
        raw_plat = raw.get("by_platform")
        if isinstance(raw_plat, Mapping):
            for pkey, pval in raw_plat.items():
                if not isinstance(pkey, str) or not isinstance(pval, Mapping):
                    continue
                pkpis = {key: _safe_nonneg_int(pval.get(key, 0)) for key in KPI_KEYS}
                if verify_kpi_partition(pkpis):
                    by_platform[_sanitize_platform(pkey)] = pkpis

        by_reason_code: dict[str, int] = {}
        raw_reasons = raw.get("by_reason_code")
        if isinstance(raw_reasons, Mapping):
            for rkey, rval in raw_reasons.items():
                cleaned = _CODE_CLEAN_RE.sub("", str(rkey or "").strip().upper())[:64]
                count = _safe_nonneg_int(rval)
                if cleaned and count > 0:
                    by_reason_code[cleaned] = by_reason_code.get(cleaned, 0) + count

        skip_reasons: dict[str, int] = {}
        raw_skips = raw.get("skip_reasons")
        if isinstance(raw_skips, Mapping):
            for skey, sval in raw_skips.items():
                cleaned = _CODE_CLEAN_RE.sub("", str(skey or "").strip().upper())[:64]
                count = _safe_nonneg_int(sval)
                if cleaned and count > 0:
                    skip_reasons[cleaned] = skip_reasons.get(cleaned, 0) + count

        recent_timings: list[dict[str, Any]] = []
        raw_timings = raw.get("recent_timings")
        if isinstance(raw_timings, list):
            for item in raw_timings[-MAX_SNAPSHOT_LATENCY_SAMPLES:]:
                if not isinstance(item, Mapping):
                    continue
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
            "by_reason_code": by_reason_code,
            "skip_reasons": skip_reasons,
            "aux_tokens_total": _safe_nonneg_int(raw.get("aux_tokens_total")),
            "aux_stage_timeouts_total": _safe_nonneg_int(raw.get("aux_stage_timeouts_total")),
            "pre_verify_nudges_total": _safe_nonneg_int(raw.get("pre_verify_nudges_total")),
            "recent_timings": recent_timings,
        }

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
        with path_lock(self.snapshot_path):
            snap = self._normalize_snapshot(read_json_safe(self.snapshot_path, {}))
            _apply_outcome_to_kpis(snap["kpis"], outcome)

            plat_kpis = snap["by_platform"].get(platform)
            if plat_kpis is None:
                plat_kpis = _zero_kpis()
                snap["by_platform"][platform] = plat_kpis
            _apply_outcome_to_kpis(plat_kpis, outcome)

            if outcome == OUTCOME_SKIPPED:
                for code in codes or ("SKIP_UNSPECIFIED",):
                    snap["skip_reasons"][code] = snap["skip_reasons"].get(code, 0) + 1
            else:
                for code in codes:
                    snap["by_reason_code"][code] = snap["by_reason_code"].get(code, 0) + 1
                snap["recent_timings"].append(
                    {
                        "outcome": outcome,
                        "platform": platform,
                        "tier1_ms": tier1_ms,
                        "verifier_ms": verifier_ms,
                        "iter_ms": list(iter_ms),
                        "total_ms": total_ms,
                    }
                )
                if len(snap["recent_timings"]) > MAX_SNAPSHOT_LATENCY_SAMPLES:
                    snap["recent_timings"] = snap["recent_timings"][-MAX_SNAPSHOT_LATENCY_SAMPLES:]

            snap["aux_tokens_total"] += aux_tokens
            snap["aux_stage_timeouts_total"] += aux_stage_timeouts
            if pre_verify_nudged:
                snap["pre_verify_nudges_total"] += 1
            snap["updated_at"] = event_record["ts"]

            if not verify_kpi_partition(snap["kpis"]) or not verify_kpi_partition(plat_kpis):
                raise RuntimeError("KPI partition invariant violated after outcome increment")

            atomic_write_json(self.snapshot_path, snap)

        # Step 3: Zero-PII structured logging (after all file locks are released).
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
        return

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
        for fkey in sorted(static_fields.keys()):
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
        """Read ``kpi_snapshot.json`` safely under ``path_lock``."""
        with path_lock(self.snapshot_path):
            if not self.snapshot_path.exists():
                return self._empty_snapshot()
            return self._normalize_snapshot(read_json_safe(self.snapshot_path, {}))

    def compute_window_report(
        self,
        *,
        window: int = DEFAULT_ROLLING_WINDOW,
        platform_filter: str | None = None,
    ) -> dict[str, Any]:
        """Compute cumulative & rolling-window KPIs plus p50/p95/max stage & iter latencies."""
        eff_window = min(MAX_ROLLING_WINDOW, max(1, int(window)))
        norm_platform = (
            _sanitize_platform(platform_filter)
            if platform_filter is not None and str(platform_filter).strip()
            else None
        )

        # Sequential non-nested lock reads: snapshot first, JSONL tail second (P2-B).
        snap = self.read_snapshot()
        tail_scan_limit = max(eff_window * 8, MAX_SNAPSHOT_LATENCY_SAMPLES)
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

        if norm_platform is None:
            cumulative_kpis = dict(snap["kpis"])
            cumulative_reasons = dict(sorted(snap["by_reason_code"].items()))
            cumulative_skips = dict(sorted(snap["skip_reasons"].items()))
        else:
            cumulative_kpis = dict(snap["by_platform"].get(norm_platform, _zero_kpis()))
            cumulative_reasons = {}
            cumulative_skips = {}
            for ev in settled_events:
                ev_codes = _sanitize_codes(list(ev.get("codes") or ()))
                if ev.get("outcome") == OUTCOME_SKIPPED:
                    for c in ev_codes or ("SKIP_UNSPECIFIED",):
                        cumulative_skips[c] = cumulative_skips.get(c, 0) + 1
                else:
                    for c in ev_codes:
                        cumulative_reasons[c] = cumulative_reasons.get(c, 0) + 1
            cumulative_reasons = dict(sorted(cumulative_reasons.items()))
            cumulative_skips = dict(sorted(cumulative_skips.items()))

        # Rolling window KPIs across the last W settled turns matching platform_filter.
        window_slice = settled_events[-eff_window:]
        window_kpis = _zero_kpis()
        window_reasons: dict[str, int] = {}
        window_skips: dict[str, int] = {}
        for ev in window_slice:
            ev_outcome = str(ev["outcome"])
            _apply_outcome_to_kpis(window_kpis, ev_outcome)
            ev_codes = _sanitize_codes(list(ev.get("codes") or ()))
            if ev_outcome == OUTCOME_SKIPPED:
                for c in ev_codes or ("SKIP_UNSPECIFIED",):
                    window_skips[c] = window_skips.get(c, 0) + 1
            else:
                for c in ev_codes:
                    window_reasons[c] = window_reasons.get(c, 0) + 1

        # Latency series over the last W evaluated turns matching platform_filter.
        snap_samples = [
            s
            for s in snap["recent_timings"]
            if norm_platform is None or s.get("platform") == norm_platform
        ]
        if len(snap_samples) >= eff_window or not settled_events:
            eval_samples = snap_samples[-eff_window:]
        else:
            ev_evaluated = [
                {
                    "outcome": str(ev["outcome"]),
                    "platform": _sanitize_platform(str(ev.get("platform") or "")),
                    "tier1_ms": _safe_ms(ev.get("tier1_ms")),
                    "verifier_ms": _safe_ms(ev.get("verifier_ms")),
                    "iter_ms": [
                        _safe_ms(x)
                        for x in (ev.get("iter_ms") or ())
                        if isinstance(ev.get("iter_ms"), (list, tuple))
                    ],
                    "total_ms": _safe_ms(ev.get("total_ms")),
                }
                for ev in settled_events
                if ev.get("outcome") in EVALUATED_OUTCOMES
            ]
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
            "aux_tokens_total": snap["aux_tokens_total"],
            "aux_stage_timeouts_total": snap["aux_stage_timeouts_total"],
            "pre_verify_nudges_total": snap["pre_verify_nudges_total"],
        }

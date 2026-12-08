"""Non-nested cross-process file locking and atomic 0600 JSON/JSONL persistence for ``hermes-reflexion``."""

from __future__ import annotations

import contextlib
import copy
import json
import os
import re
import tempfile
import threading
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

try:
    from .constants import (
        JSONL_TAIL_CHUNK_BYTES,
        MAX_TELEMETRY_BYTES,
        STORE_DIR_MODE,
        STORE_FILE_MODE,
    )
except ImportError:
    from constants import (  # type: ignore[no-redef]
        JSONL_TAIL_CHUNK_BYTES,
        MAX_TELEMETRY_BYTES,
        STORE_DIR_MODE,
        STORE_FILE_MODE,
    )

__all__ = [
    "append_jsonl_rotating",
    "atomic_write_json",
    "atomic_write_text",
    "path_lock",
    "read_json_safe",
    "read_jsonl_tail",
]

_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCAL = threading.local()
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def _sanitize_utf8(text: str) -> str:
    """Replace lone UTF-16 surrogates so UTF-8 disk writes never raise ``UnicodeEncodeError``."""
    return _SURROGATE_RE.sub("\ufffd", text)


def _held_locks() -> set[str]:
    held: set[str] | None = getattr(_THREAD_LOCAL, "held_locks", None)
    if held is None:
        held = set()
        _THREAD_LOCAL.held_locks = held
    return held


def _thread_lock_for(lock_key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _PATH_LOCKS.get(lock_key)
        if lock is None:
            if len(_PATH_LOCKS) >= 1024:
                # Prune unlocked entries only so active locks remain stable.
                unlocked = [k for k, v in _PATH_LOCKS.items() if not v.locked()]
                for k in unlocked[:512]:
                    _PATH_LOCKS.pop(k, None)
            lock = threading.Lock()
            _PATH_LOCKS[lock_key] = lock
        return lock


def _ensure_parent_dir(directory: Path) -> None:
    existed = directory.exists()
    directory.mkdir(mode=STORE_DIR_MODE, parents=True, exist_ok=True)
    if not existed:
        try:
            os.chmod(directory, STORE_DIR_MODE)
        except OSError:
            pass


def _acquire_os_lock(fd: int) -> None:
    if os.name == "nt":  # pragma: no cover - exercised on Windows hosts
        import msvcrt

        try:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
        except OSError:
            pass
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)


def _release_os_lock(fd: int) -> None:
    try:
        if os.name == "nt":  # pragma: no cover - exercised on Windows hosts
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


@contextlib.contextmanager
def path_lock(target_path: Path) -> Iterator[None]:
    """Exclusive non-nested cross-thread and cross-process lock on sibling ``.{name}.lock`` (P0-4, P2-B).

    Enforces a strict single-file-lock-per-thread hierarchy: attempting to enter a second
    ``path_lock`` while one is already held by the current thread raises ``RuntimeError``.
    """
    held = _held_locks()
    if held:
        raise RuntimeError("Nested path_lock acquisition is forbidden")

    target = Path(target_path)
    _ensure_parent_dir(target.parent)
    lock_path = target.with_name(f".{target.name}.lock")
    lock_key = str(lock_path.resolve(strict=False))
    tlock = _thread_lock_for(lock_key)

    with tlock:
        held.add(lock_key)
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, STORE_FILE_MODE)
            try:
                try:
                    os.chmod(lock_path, STORE_FILE_MODE)
                except OSError:
                    pass
                _acquire_os_lock(fd)
                try:
                    yield
                finally:
                    _release_os_lock(fd)
            finally:
                os.close(fd)
        finally:
            held.discard(lock_key)


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via sibling temp file, ``0o600`` mode, ``fsync``, and ``os.replace``."""
    target = Path(path)
    _ensure_parent_dir(target.parent)
    payload_bytes = _sanitize_utf8(text).encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            try:
                os.chmod(tmp_path, STORE_FILE_MODE)
            except OSError:
                pass
            fh.write(payload_bytes)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, target)
        try:
            os.chmod(target, STORE_FILE_MODE)
        except OSError:
            pass
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def atomic_write_json(path: Path, payload: Any) -> None:
    """Serialize ``payload`` as strict JSON and replace ``path`` atomically with ``0o600`` permissions."""
    serialized = json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    atomic_write_text(path, serialized)


def _clone_default(default: Any) -> Any:
    if isinstance(default, (dict, list, set)):
        return copy.deepcopy(default)
    return default


def read_json_safe(path: Path, default: Any = None) -> Any:
    """Read JSON from ``path``, returning ``default`` on missing, unreadable, or malformed files."""
    target = Path(path)
    if not target.is_file():
        return _clone_default(default)
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, TypeError):
        return _clone_default(default)


def append_jsonl_rotating(
    path: Path,
    record: Mapping[str, Any],
    *,
    max_bytes: int = MAX_TELEMETRY_BYTES,
) -> None:
    """Append a single JSONL record under ``path_lock(path)``, rotating to ``.1`` above ``max_bytes``."""
    target = Path(path)
    cap = max(1, int(max_bytes))
    line = json.dumps(dict(record), ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"
    payload_bytes = _sanitize_utf8(line).encode("utf-8")

    with path_lock(target):
        try:
            current_size = target.stat().st_size if target.exists() else 0
        except OSError:
            current_size = 0

        if current_size > 0 and (current_size >= cap or current_size + len(payload_bytes) > cap):
            rotated = target.with_name(f"{target.name}.1")
            try:
                os.replace(target, rotated)
                try:
                    os.chmod(rotated, STORE_FILE_MODE)
                except OSError:
                    pass
            except FileNotFoundError:
                pass

        fd = os.open(str(target), os.O_CREAT | os.O_WRONLY | os.O_APPEND, STORE_FILE_MODE)
        try:
            view = memoryview(payload_bytes)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write to JSONL store")
                written += n
        finally:
            os.close(fd)
        try:
            os.chmod(target, STORE_FILE_MODE)
        except OSError:
            pass


def _read_jsonl_all_unlocked(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        with path.open("rb") as fh:
            for raw_line in fh:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                if isinstance(parsed, dict):
                    rows.append(parsed)
    except OSError:
        return []
    return rows


def _read_jsonl_tail_unlocked(path: Path, limit: int) -> list[dict[str, Any]]:
    if limit <= 0 or not path.is_file():
        return []
    matched_rev: list[dict[str, Any]] = []
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            carry = b""
            while pos > 0 and len(matched_rev) < limit:
                read_size = min(JSONL_TAIL_CHUNK_BYTES, pos)
                pos -= read_size
                fh.seek(pos)
                chunk = fh.read(read_size) + carry
                lines = chunk.split(b"\n")
                carry = lines[0] if pos > 0 else b""
                tail_lines = lines[1:] if pos > 0 else lines
                for raw_line in reversed(tail_lines):
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    try:
                        parsed = json.loads(stripped.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        continue
                    if isinstance(parsed, dict):
                        matched_rev.append(parsed)
                        if len(matched_rev) >= limit:
                            break
            if pos == 0 and carry.strip() and len(matched_rev) < limit:
                try:
                    parsed = json.loads(carry.decode("utf-8"))
                    if isinstance(parsed, dict):
                        matched_rev.append(parsed)
                except (UnicodeDecodeError, ValueError):
                    pass
    except OSError:
        return []
    matched_rev.reverse()
    return matched_rev


def read_jsonl_tail(
    path: Path,
    *,
    limit: int | None = None,
    include_rotated: bool = True,
) -> list[dict[str, Any]]:
    """Read chronologically ordered JSONL records under ``path_lock(path)`` (oldest -> newest)."""
    if limit is not None and limit <= 0:
        return []

    target = Path(path)
    rotated = target.with_name(f"{target.name}.1")

    with path_lock(target):
        if limit is None:
            rows: list[dict[str, Any]] = []
            if include_rotated and rotated.is_file():
                rows.extend(_read_jsonl_all_unlocked(rotated))
            if target.is_file():
                rows.extend(_read_jsonl_all_unlocked(target))
            return rows

        recent = _read_jsonl_tail_unlocked(target, limit)
        if len(recent) < limit and include_rotated and rotated.is_file():
            older = _read_jsonl_tail_unlocked(rotated, limit - len(recent))
            return older + recent
        return recent

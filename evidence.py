"""Bounded, secret-redacted Evidence Ledger and prompt normalizer for hermes-reflexion.

Captures normalized tool-execution evidence per active turn in memory without
persisting raw tool outputs to disk or logs. Enforces capture-time local
credential scrubbing (`agent.redact.redact_sensitive_text` + pure-stdlib
fallback) and parent-bridged `ctx.redact_text` under `plugins.isolation: host`.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

try:
    from .constants import (
        BENIGN_EXIT1_COMMANDS,
        MAX_EVIDENCE_EXCERPT_CHARS,
        MAX_EVIDENCE_ITEMS_PER_TURN,
        MAX_TOTAL_EVIDENCE_PROMPT_CHARS,
        TEST_RUNNER_PREFIXES,
    )
except ImportError:
    try:
        from constants import (  # type: ignore[no-redef]
            BENIGN_EXIT1_COMMANDS,
            MAX_EVIDENCE_EXCERPT_CHARS,
            MAX_EVIDENCE_ITEMS_PER_TURN,
            MAX_TOTAL_EVIDENCE_PROMPT_CHARS,
            TEST_RUNNER_PREFIXES,
        )
    except ImportError:
        MAX_EVIDENCE_ITEMS_PER_TURN = 24
        MAX_EVIDENCE_EXCERPT_CHARS = 1600
        MAX_TOTAL_EVIDENCE_PROMPT_CHARS = 12000
        BENIGN_EXIT1_COMMANDS = frozenset(
            {"grep", "rg", "egrep", "fgrep", "diff", "cmp", "test", "[", "which", "lsof", "pgrep"}
        )
        TEST_RUNNER_PREFIXES = (
            "pytest",
            "python -m pytest",
            "python3 -m pytest",
            "cargo test",
            "npm test",
            "pnpm test",
            "yarn test",
            "go test",
            "ruff",
            "mypy",
            "tsc",
            "scripts/run_tests.sh",
        )

try:
    from agent.redact import redact_sensitive_text as _hermes_redact_sensitive_text
except Exception:  # pragma: no cover - standalone execution outside Hermes environment
    _hermes_redact_sensitive_text = None  # type: ignore[assignment]

__all__ = [
    "EvidenceItem",
    "EvidenceLedger",
    "PromptConstraints",
    "bridge_redact",
    "local_redact",
    "normalize_user_message",
]

# ---------------------------------------------------------------------------
# Pure-stdlib fallback secret redaction patterns
# ---------------------------------------------------------------------------

_FALLBACK_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_FALLBACK_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")
_FALLBACK_GH_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")
_FALLBACK_AKIA_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
_FALLBACK_BEARER_RE = re.compile(
    r"(?<![A-Za-z0-9_])Bearer\s+[A-Za-z0-9._~+/=-]{16,}",
    re.IGNORECASE,
)
_FALLBACK_KV_SECRET_RE = re.compile(
    r"(?P<prefix>"
    r"(?<![A-Za-z])(?:[A-Za-z0-9_.-]*?_)?(?:api[_-]?key|access[_-]?token|refresh[_-]?token"
    r"|auth[_-]?token|client[_-]?secret|token|secret|password|passwd)(?![A-Za-z0-9_])"
    r"['\"]?\s*[:=]\s*['\"]?"
    r")"
    r"(?P<val>[^\s'\",;}\]]{8,})",
    re.IGNORECASE,
)
_FALLBACK_URL_USERINFO_RE = re.compile(r"://[^/\s:@]+:[^/\s@]+@")

_SKIP_SECRET_VALUES = frozenset({"true", "false", "null", "none", "undefined"})
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})

# ---------------------------------------------------------------------------
# Multimodal & structural prompt constraint patterns
# ---------------------------------------------------------------------------

_TEXT_PART_TYPES = frozenset({"text", "input_text", "output_text"})
_ATTACHMENT_KEYS = ("image_url", "input_image", "audio", "input_audio", "file", "input_file", "video")

# Reject `.json` file suffixes (`package.json`) and attribute lookups (`json.loads`).
_JSON_TOKEN = r"(?<![.\w/-])json(?![\w-]|\.[A-Za-z0-9_])"
_JSON_ONLY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"\b(?:return|respond|reply|output|emit|produce|provide|answer)\b"
        rf"(?:\s+(?:with|in|as|using))?"
        rf"(?:\s+(?:only|strictly|exclusively|purely|solely|just))+"
        rf"(?:\s+(?:with|in|as|using))?"
        rf"\s+(?:a\s+|an\s+)?(?:valid\s+|strict\s+|raw\s+|pure\s+|minified\s+|single\s+)*{_JSON_TOKEN}"
        rf"(?:\s+(?:object|array|document|payload|value|response|output))?",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:return|respond|reply|output|emit|produce)\s+"
        rf"(?:with\s+|in\s+|as\s+)?"
        rf"(?:a\s+|an\s+)?"
        rf"(?:"
        rf"(?:strict|raw|pure)\s+(?:valid\s+)?{_JSON_TOKEN}"
        rf"|single\s+(?:valid\s+|strict\s+|raw\s+)?{_JSON_TOKEN}\s+(?:object|array|document|payload|value)"
        rf")",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?:^|[,;:\n]|\b(?:return|respond|reply|output|emit|format)\b[^\n.!?]{{0,48}}?)"
        rf"\s*(?:valid\s+|strict\s+|raw\s+|pure\s+)*{_JSON_TOKEN}\s+only\b",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?:"
        rf"\b(?:no\s+(?:prose|explanation|markdown|commentary|extra\s+text)"
        rf"|without\s+(?:any\s+)?(?:prose|explanation|markdown|code\s+fences?))\b"
        rf"[^\n]{{0,64}}?{_JSON_TOKEN}"
        rf"|{_JSON_TOKEN}(?:\s+(?:object|array|output|response|only))?[^\n]{{0,64}}?"
        rf"\b(?:no\s+(?:prose|explanation|markdown|commentary|extra\s+text)"
        rf"|without\s+(?:any\s+)?(?:prose|explanation|markdown|code\s+fences?))\b"
        rf")",
        re.IGNORECASE,
    ),
)

# ---------------------------------------------------------------------------
# Tool result & shell command classification patterns
# ---------------------------------------------------------------------------

_EXIT_CODE_KEYS = ("exit_code", "returncode", "return_code", "exit_status", "exitCode")
_EXIT_CODE_TEXT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:^|\b)(?:exit\s+code|exit_code|returncode|return\s+code|exit\s+status)\s*[:=]\s*(-?\d+)\b",
        re.IGNORECASE | re.MULTILINE,
    ),
    re.compile(r"\bexited\s+with\s+(?:code|status)\s+(-?\d+)\b", re.IGNORECASE),
    re.compile(r"\[exit\s+(-?\d+)\]", re.IGNORECASE),
)
_RAW_ERROR_PREFIX_RE = re.compile(
    r"^\s*(?:Error:|ERROR:|ToolError:|BLOCKED:|Traceback \(most recent call last\):)"
)
_FATAL_PROBE_STDERR_RE = re.compile(
    r"Traceback \(most recent call last\):"
    r"|\bcommand not found\b"
    r"|\bsyntax error(?:\s+near|:|\b)"
    r"|\bregex parse error\b"
    r"|^(?:grep|rg|egrep|fgrep|diff|cmp|test|\[|which|lsof|pgrep|git|(?:/usr)?/bin/\S+|(?:ba|z|k|da)?sh)"
    r":\s*.*(?:"
    r"No such file or directory|Permission denied|invalid option|unrecognized option"
    r"|unknown option|illegal option|bad pattern|fatal:"
    r")",
    re.IGNORECASE | re.MULTILINE,
)

_LEADING_CD_RE = re.compile(
    r"^\s*(?:cd|pushd)\s+(?:'[^']*'|\"[^\"]*\"|[^;&|\n]+?)\s*(?:&&|;)\s*"
)
_LEADING_EXPORT_RE = re.compile(
    r"^\s*export\s+(?:[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|\S*)\s*)+(?:&&|;)\s*"
)
_LEADING_ENV_RE = re.compile(
    r"^\s*(?:env\s+)?(?:[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|\S*)\s+)+"
)
_SHELL_WRAPPER_RE = re.compile(
    r"^\s*(?:(?:/usr)?/bin/)?(?:ba|z|da|k)?sh\s+-[A-Za-z]*c\s+(['\"])([\s\S]+)\1\s*$"
)
_RUNNER_WRAPPER_RE = re.compile(
    r"^(?:uv\s+run|poetry\s+run|pipenv\s+run|npx(?:\s+--no-install)?)\s+"
)

_PRE_REDACT_HALF_WINDOW = MAX_EVIDENCE_EXCERPT_CHARS * 4
_ELISION_MARKER = "\n...[elided]...\n"


def _mask_kv_secret(match: re.Match[str]) -> str:
    prefix = match.group("prefix")
    val = match.group("val")
    lower_val = val.lower()
    if (
        lower_val in _SKIP_SECRET_VALUES
        or "«redacted" in val
        or "[redacted" in lower_val
        or val.strip("*") == ""
        or val.startswith(("os.getenv", "os.environ", "process.env", "$"))
    ):
        return match.group(0)
    return f"{prefix}«redacted»"


def _stdlib_redact_fallback(text: str) -> str:
    """Pure-stdlib credential and URL-userinfo scrubber."""
    if not text:
        return ""
    out = _FALLBACK_PRIVATE_KEY_RE.sub("«redacted:private-key»", text)
    out = _FALLBACK_SK_RE.sub("«redacted:sk-…»", out)
    out = _FALLBACK_GH_RE.sub("«redacted:gh_…»", out)
    out = _FALLBACK_AKIA_RE.sub("«redacted:AKIA…»", out)
    out = _FALLBACK_BEARER_RE.sub("Bearer «redacted»", out)
    out = _FALLBACK_KV_SECRET_RE.sub(_mask_kv_secret, out)
    out = _FALLBACK_URL_USERINFO_RE.sub("://«redacted»@", out)
    return out


def _stdlib_redact_enabled() -> bool:
    return os.getenv("HERMES_REDACT_SECRETS", "true").strip().lower() in _TRUTHY_ENV_VALUES


def local_redact(text: str, *, force: bool = True) -> str:
    """Scrub credentials locally via public Hermes `redact_sensitive_text` + stdlib fallback.

    Never raises on malformed or non-string inputs.
    """
    if text is None:
        return ""
    try:
        raw = text if isinstance(text, str) else str(text)
    except Exception:
        return ""
    if not raw:
        return ""

    hermes_applied = False
    out = raw
    if _hermes_redact_sensitive_text is not None:
        try:
            candidate = _hermes_redact_sensitive_text(
                raw,
                force=force,
                file_read=True,
                secret_file=True,
                redact_url_credentials=True,
            )
            if isinstance(candidate, str):
                out = candidate
                hermes_applied = True
        except Exception:
            hermes_applied = False

    if force or (not hermes_applied and _stdlib_redact_enabled()):
        try:
            out = _stdlib_redact_fallback(out)
        except Exception:
            return "[redaction-unavailable]"
    return out


def bridge_redact(ctx: Any, text: str, *, force: bool = True) -> str:
    """Scrub credentials via parent-bridged `ctx.redact_text` first (`P1-A`), then local fallback.

    Under `plugins.isolation: host`, `ctx.redact_text` executes in the parent Hermes
    process where vault secrets, secret sources, plugin-registered redaction patterns,
    and profile `security.redact_secrets` policies live. When `force=True`, also runs
    `local_redact(..., force=True)` on the returned string so unit-test context stubs
    that echo raw strings still scrub obvious tokens.
    """
    if text is None:
        return ""
    try:
        raw = text if isinstance(text, str) else str(text)
    except Exception:
        return ""
    if not raw:
        return ""

    redact_fn = getattr(ctx, "redact_text", None) if ctx is not None else None
    if callable(redact_fn):
        try:
            bridged = redact_fn(raw, force=force)
            if isinstance(bridged, str):
                return local_redact(bridged, force=True) if force else bridged
        except Exception:
            pass
    return local_redact(raw, force=force)


@dataclass(frozen=True)
class PromptConstraints:
    """Machine-checkable structural output constraints extracted from the user prompt."""

    json_only: bool = False
    attachment_count: int = 0
    has_constraints: bool = False

    def __post_init__(self) -> None:
        if self.json_only and not self.has_constraints:
            object.__setattr__(self, "has_constraints", True)


def _detect_json_only(text: str) -> bool:
    if not text or "json" not in text.lower():
        return False
    return any(pattern.search(text) is not None for pattern in _JSON_ONLY_PATTERNS)


def _extract_content_parts(parts: list[Any] | tuple[Any, ...]) -> tuple[list[str], int]:
    text_blocks: list[str] = []
    attachments = 0
    for part in parts:
        if part is None:
            continue
        if isinstance(part, str):
            if part:
                text_blocks.append(part)
            continue
        if isinstance(part, Mapping):
            part_type = str(part.get("type") or "").strip().lower()
            if part_type in _TEXT_PART_TYPES or (not part_type and isinstance(part.get("text"), str)):
                txt = part.get("text")
                if isinstance(txt, str) and txt:
                    text_blocks.append(txt)
            elif part_type or any(k in part for k in _ATTACHMENT_KEYS):
                attachments += 1
            continue

        part_type = str(getattr(part, "type", "") or "").strip().lower()
        if part_type in _TEXT_PART_TYPES or (
            not part_type and isinstance(getattr(part, "text", None), str)
        ):
            txt = getattr(part, "text", "")
            if isinstance(txt, str) and txt:
                text_blocks.append(txt)
        elif part_type or any(getattr(part, k, None) is not None for k in _ATTACHMENT_KEYS):
            attachments += 1
    return text_blocks, attachments


def normalize_user_message(user_message: Any) -> tuple[str, PromptConstraints]:
    """Normalize string or multimodal OpenAI/Hermes `user_message` and redact secrets.

    Never reads or stringifies binary/base64 attachment payloads.
    """
    attachment_count = 0
    raw_text = ""

    if user_message is None:
        raw_text = ""
    elif isinstance(user_message, str):
        raw_text = user_message
    elif isinstance(user_message, (list, tuple)):
        blocks, attachment_count = _extract_content_parts(user_message)
        raw_text = "\n".join(blocks)
    elif isinstance(user_message, Mapping):
        if "content" in user_message and "type" not in user_message:
            inner = user_message.get("content")
            if isinstance(inner, str):
                raw_text = inner
            elif isinstance(inner, (list, tuple)):
                blocks, attachment_count = _extract_content_parts(inner)
                raw_text = "\n".join(blocks)
        else:
            blocks, attachment_count = _extract_content_parts([user_message])
            raw_text = "\n".join(blocks)
    else:
        try:
            raw_text = str(user_message)
        except Exception:
            raw_text = ""

    redacted = local_redact(raw_text, force=True)
    json_only = _detect_json_only(redacted)
    constraints = PromptConstraints(
        json_only=json_only,
        attachment_count=attachment_count,
        has_constraints=bool(json_only),
    )
    return redacted, constraints


@dataclass
class EvidenceItem:
    """Normalized, secret-redacted record of a single tool invocation within a turn."""

    call_index: int
    tool_name: str
    status: str
    error_type: str | None
    exit_code: int | None
    benign_probe_exit: bool
    is_test_command: bool
    duration_ms: int
    redacted_excerpt: str
    recovered_by_later_call: bool = False


def _elide_head_tail(text: str, max_chars: int) -> str:
    """Elide middle of `text` to at most `max_chars` without splitting `«redacted…»` sentinels."""
    if max_chars <= 0 or not text:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= len(_ELISION_MARKER) + 4:
        return text[:max_chars]

    budget = max_chars - len(_ELISION_MARKER)
    head_end = budget // 2
    tail_start = len(text) - (budget - head_end)

    # Avoid slicing inside an open `«...»` redaction sentinel at the head cut.
    last_open = text.rfind("«", 0, head_end)
    if last_open != -1 and text.find("»", last_open, head_end) == -1:
        head_end = last_open

    # Avoid slicing inside an open `«...»` redaction sentinel at the tail cut.
    first_close = text.find("»", tail_start)
    if first_close != -1:
        first_open = text.find("«", tail_start, first_close)
        if first_open == -1:
            tail_start = first_close + 1

    return f"{text[:head_end]}{_ELISION_MARKER}{text[tail_start:]}"[:max_chars]


def _redact_and_bound_excerpt(raw_text: str, max_chars: int) -> str:
    if not raw_text or max_chars <= 0:
        return ""
    # Pre-window huge outputs before regex passes while keeping wide margins around cut points
    # so credentials straddling the final `max_chars // 2` boundary are still matched intact.
    working = raw_text
    if len(working) > _PRE_REDACT_HALF_WINDOW * 2 + 64:
        working = (
            f"{working[:_PRE_REDACT_HALF_WINDOW]}\n"
            f"{working[-_PRE_REDACT_HALF_WINDOW:]}"
        )
    redacted = local_redact(working, force=True)
    return _elide_head_tail(redacted, max_chars)


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if re.fullmatch(r"-?\d+", stripped):
            try:
                return int(stripped)
            except ValueError:
                return None
    return None


def _extract_exit_code(parsed_dict: Mapping[str, Any] | None, text: str) -> int | None:
    if parsed_dict is not None:
        for key in _EXIT_CODE_KEYS:
            if key in parsed_dict:
                coerced = _coerce_int(parsed_dict.get(key))
                if coerced is not None:
                    return coerced
        for nested_key in ("metadata", "result", "details"):
            nested = parsed_dict.get(nested_key)
            if isinstance(nested, Mapping):
                for key in _EXIT_CODE_KEYS:
                    if key in nested:
                        coerced = _coerce_int(nested.get(key))
                        if coerced is not None:
                            return coerced
        return None

    if text:
        for pattern in _EXIT_CODE_TEXT_PATTERNS:
            match = pattern.search(text)
            if match is not None:
                try:
                    return int(match.group(1))
                except ValueError:
                    continue
    return None


def _parse_tool_result(result: Any) -> tuple[Mapping[str, Any] | None, str, str]:
    """Return `(parsed_mapping, full_text_for_excerpt, diagnostic_text_for_stderr)`."""
    if result is None:
        return None, "", ""
    if isinstance(result, Mapping):
        try:
            serialized = json.dumps(result, ensure_ascii=False, default=str)
        except Exception:
            serialized = str(result)
        diag_parts = [
            str(result.get(k))
            for k in ("stderr", "output", "stdout", "error", "message")
            if isinstance(result.get(k), str) and result.get(k)
        ]
        return result, serialized, "\n".join(diag_parts) if diag_parts else serialized

    if isinstance(result, (list, tuple)):
        blocks, attachments = _extract_content_parts(result)
        if blocks or attachments:
            summary = "\n".join(blocks)
            if attachments:
                tag = f"[{attachments} non-text attachment(s)]"
                summary = f"{summary}\n{tag}".strip()
            return None, summary, summary
        try:
            serialized = json.dumps(result, ensure_ascii=False, default=str)
        except Exception:
            serialized = str(result)
        return None, serialized, serialized

    raw_text = result if isinstance(result, str) else str(result)
    stripped = raw_text.lstrip()
    if stripped.startswith("{"):
        try:
            loaded = json.loads(raw_text)
            if isinstance(loaded, Mapping):
                diag_parts = [
                    str(loaded.get(k))
                    for k in ("stderr", "output", "stdout", "error", "message")
                    if isinstance(loaded.get(k), str) and loaded.get(k)
                ]
                return loaded, raw_text, "\n".join(diag_parts) if diag_parts else raw_text
        except Exception:
            pass
    return None, raw_text, raw_text


def _normalize_status(
    explicit_status: str | None,
    parsed_dict: Mapping[str, Any] | None,
    raw_text: str,
    exit_code: int | None,
    error_type: str | None,
) -> str:
    has_explicit_ok = False
    if explicit_status is not None and str(explicit_status).strip():
        lowered = str(explicit_status).strip().lower()
        if lowered in {"cancelled", "canceled"}:
            return "cancelled"
        if lowered in {"blocked", "denied", "refused"}:
            return "blocked"
        if lowered not in {"ok", "success", "succeeded", "completed"}:
            return "error"
        has_explicit_ok = True

    if parsed_dict is not None:
        raw_status = str(parsed_dict.get("status") or "").strip().lower()
        if raw_status in {"cancelled", "canceled"}:
            return "cancelled"
        if raw_status in {"blocked", "denied"}:
            return "blocked"
        if raw_status in {"error", "failed", "failure", "degraded", "timeout", "timed_out"}:
            return "error"
        if exit_code is not None and exit_code != 0:
            return "error"
        if (
            parsed_dict.get("success") is False
            or parsed_dict.get("ok") is False
            or parsed_dict.get("isError") is True
            or parsed_dict.get("is_error") is True
            or bool(parsed_dict.get("error"))
        ):
            return "error"
        return "ok"

    if exit_code is not None and exit_code != 0:
        return "error"
    if error_type:
        return "error"
    if not has_explicit_ok and raw_text and _RAW_ERROR_PREFIX_RE.search(raw_text):
        return "error"
    return "ok"


def _extract_command_string(tool_name: str, args: Mapping[str, Any] | None) -> str:
    mapping: Mapping[str, Any] | None = None
    if isinstance(args, Mapping):
        mapping = args
    elif isinstance(args, str) and args.lstrip().startswith("{"):
        try:
            loaded = json.loads(args)
            if isinstance(loaded, Mapping):
                mapping = loaded
        except Exception:
            mapping = None

    if mapping is not None:
        for key in ("command", "cmd"):
            val = mapping.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, (list, tuple)) and val:
                return " ".join(str(part) for part in val if part is not None).strip()

    if tool_name in BENIGN_EXIT1_COMMANDS:
        return tool_name
    return ""


def _strip_command_prefixes(cmd: str) -> str:
    cur = cmd.strip()
    if not cur:
        return ""
    wrapped = _SHELL_WRAPPER_RE.match(cur)
    if wrapped is not None:
        cur = wrapped.group(2).strip()

    for _ in range(4):
        prev = cur
        cur = _LEADING_CD_RE.sub("", cur)
        cur = _LEADING_EXPORT_RE.sub("", cur)
        cur = _LEADING_ENV_RE.sub("", cur)
        cur = cur.lstrip()
        if cur == prev:
            break

    cur = _RUNNER_WRAPPER_RE.sub("", cur).lstrip()
    cur = cur.removeprefix("./")
    return cur


def _split_top_level_and_segments(cmd: str) -> list[str]:
    """Split shell `&&` / `;` command segments outside single/double quotes."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and quote != "'":
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            buf.append(ch)
            i += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ";":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 1
            continue
        if ch == "&" and i + 1 < n and cmd[i + 1] == "&":
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf = []
            i += 2
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _matches_prefix_boundary(candidate: str, prefix: str) -> bool:
    if not candidate.startswith(prefix):
        return False
    if len(candidate) == len(prefix):
        return True
    return candidate[len(prefix)] in {" ", "\t", "\n"}


def _is_test_command(command: str) -> bool:
    if not command:
        return False
    cleaned = _strip_command_prefixes(command)
    segments = [cleaned] + _split_top_level_and_segments(cleaned)
    for raw_seg in segments:
        seg = _strip_command_prefixes(raw_seg)
        if not seg:
            continue
        for prefix in TEST_RUNNER_PREFIXES:
            if _matches_prefix_boundary(seg, prefix):
                return True
        tokens = seg.split(None, 1)
        first_tok = tokens[0]
        rest = f" {tokens[1]}" if len(tokens) > 1 else ""
        if "/" in first_tok:
            if first_tok.endswith("/scripts/run_tests.sh"):
                return True
            base_seg = f"{first_tok.rsplit('/', 1)[-1]}{rest}"
            for prefix in TEST_RUNNER_PREFIXES:
                if _matches_prefix_boundary(base_seg, prefix):
                    return True
    return False


def _is_git_diff_quiet(seg: str) -> bool:
    tokens = seg.split()
    if not tokens:
        return False
    exe = tokens[0].rsplit("/", 1)[-1]
    if exe != "git":
        return False
    return "diff" in tokens[1:] and ("--quiet" in tokens[1:] or "--exit-code" in tokens[1:])


def _split_top_level_pipes(cmd: str) -> list[str]:
    """Split shell single-pipe `|` stages outside quotes (ignoring `||`)."""
    stages: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and quote != "'":
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            buf.append(ch)
            i += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == "|":
            if i + 1 < n and cmd[i + 1] == "|":
                buf.append("||")
                i += 2
                continue
            stage = "".join(buf).strip()
            if stage:
                stages.append(stage)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        stages.append(tail)
    return stages


def _is_benign_probe_exit(
    command: str,
    exit_code: int | None,
    parsed_dict: Mapping[str, Any] | None,
    diag_text: str,
) -> bool:
    if exit_code != 1 or not command:
        return False

    # Explicit non-empty separate stderr field on structured results signals a real error.
    if parsed_dict is not None:
        raw_stderr = parsed_dict.get("stderr")
        if isinstance(raw_stderr, str) and raw_stderr.strip():
            return False

    if diag_text and _FATAL_PROBE_STDERR_RE.search(diag_text):
        return False

    cleaned = _strip_command_prefixes(command)
    if not cleaned:
        return False

    # Inspect the active exit-determining stage: last `&&`/`;` segment, and final `|` pipe stage.
    and_segments = _split_top_level_and_segments(cleaned)
    last_seg = _strip_command_prefixes(and_segments[-1] if and_segments else cleaned)
    if not last_seg:
        return False

    pipe_stages = _split_top_level_pipes(last_seg)
    exit_stage = _strip_command_prefixes(pipe_stages[-1] if pipe_stages else last_seg)
    if not exit_stage:
        return False

    if _is_git_diff_quiet(exit_stage):
        return True

    tokens = exit_stage.split(None, 1)
    if not tokens:
        return False
    exe = tokens[0].rsplit("/", 1)[-1]
    return exe in BENIGN_EXIT1_COMMANDS


class EvidenceLedger:
    """Bounded per-turn in-memory store of redacted tool execution evidence."""

    def __init__(self) -> None:
        self._items: list[EvidenceItem] = []
        self._total_calls: int = 0

    @property
    def items(self) -> list[EvidenceItem]:
        return list(self._items)

    @property
    def tool_call_count(self) -> int:
        return self._total_calls

    def tool_names(self) -> tuple[str, ...]:
        seen: dict[str, None] = {}
        for item in self._items:
            if item.tool_name and item.tool_name not in seen:
                seen[item.tool_name] = None
        return tuple(seen.keys())

    def record_tool_call(
        self,
        tool_name: str,
        args: Mapping[str, Any] | None = None,
        result: Any = "",
        *,
        status: str | None = None,
        error_type: str | None = None,
        duration_ms: int = 0,
    ) -> EvidenceItem:
        """Normalize, redact, classify, and append one tool invocation."""
        self._total_calls += 1
        call_index = self._total_calls
        clean_tool = str(tool_name or "unknown").strip() or "unknown"
        safe_duration = (
            0 if isinstance(duration_ms, bool) or duration_ms is None else max(0, int(duration_ms))
        )

        parsed_dict, full_text, diag_text = _parse_tool_result(result)
        exit_code = _extract_exit_code(parsed_dict, full_text)
        effective_error_type = error_type
        if effective_error_type is None and isinstance(parsed_dict, Mapping):
            raw_et = parsed_dict.get("error_type")
            if isinstance(raw_et, str) and raw_et.strip():
                effective_error_type = raw_et.strip()[:64]

        effective_status = _normalize_status(
            status, parsed_dict, full_text, exit_code, effective_error_type
        )
        command_str = _extract_command_string(clean_tool, args)
        is_test_cmd = _is_test_command(command_str)
        benign_probe = _is_benign_probe_exit(command_str, exit_code, parsed_dict, diag_text)

        # Retry-recovery tracking (P1-2): mark prior unrecovered errors on `clean_tool` as recovered
        # when a later non-benign call to the same tool succeeds. Prior `is_test_command` failures
        # require a later `is_test_command` that succeeds with exit_code == 0 (or None when omitted).
        if effective_status == "ok" and not benign_probe:
            test_recovered_ok = is_test_cmd and (exit_code == 0 or exit_code is None)
            for prev in self._items:
                if (
                    prev.tool_name == clean_tool
                    and prev.status == "error"
                    and not prev.benign_probe_exit
                    and not prev.recovered_by_later_call
                ):
                    if prev.is_test_command:
                        if test_recovered_ok:
                            prev.recovered_by_later_call = True
                    else:
                        prev.recovered_by_later_call = True

        excerpt = _redact_and_bound_excerpt(full_text, MAX_EVIDENCE_EXCERPT_CHARS)
        item = EvidenceItem(
            call_index=call_index,
            tool_name=clean_tool,
            status=effective_status,
            error_type=effective_error_type,
            exit_code=exit_code,
            benign_probe_exit=benign_probe,
            is_test_command=is_test_cmd,
            duration_ms=safe_duration,
            redacted_excerpt=excerpt,
            recovered_by_later_call=False,
        )

        if len(self._items) >= MAX_EVIDENCE_ITEMS_PER_TURN:
            self._evict_one()
        self._items.append(item)
        return item

    def _evict_one(self) -> None:
        """Evict oldest ok/recovered/benign item first, preserving unresolved errors."""
        if not self._items:
            return
        for idx, existing in enumerate(self._items):
            if (
                existing.status == "ok"
                or existing.recovered_by_later_call
                or existing.benign_probe_exit
            ):
                self._items.pop(idx)
                return
        for idx, existing in enumerate(self._items):
            if existing.status != "error":
                self._items.pop(idx)
                return
        self._items.pop(0)

    def unresolved_errors(self) -> list[EvidenceItem]:
        return [
            item
            for item in self._items
            if item.status == "error"
            and not item.benign_probe_exit
            and not item.recovered_by_later_call
        ]

    def has_unresolved_test_failure(self) -> bool:
        if any(item.is_test_command for item in self.unresolved_errors()):
            return True
        for item in reversed(self._items):
            if item.is_test_command:
                return bool(
                    (item.exit_code is not None and item.exit_code != 0)
                    or (item.status == "error" and not item.benign_probe_exit)
                )
        return False

    def render_for_prompt(self, max_chars: int = MAX_TOTAL_EVIDENCE_PROMPT_CHARS) -> str:
        """Render a compact structured digest strictly bounded to `max_chars`."""
        cap = max(0, int(max_chars))
        if cap == 0:
            return ""
        if not self._items:
            return "<evidence_ledger tool_calls=0 />"[:cap]

        unresolved_count = len(self.unresolved_errors())
        open_tag = (
            f"<evidence_ledger tool_calls={self._total_calls} "
            f"retained={len(self._items)} unresolved_errors={unresolved_count}>"
        )
        close_tag = "</evidence_ledger>"

        headers: list[str] = []
        for item in self._items:
            parts = [f"[#{item.call_index}] tool={item.tool_name}"]
            if item.is_test_command:
                parts.append("kind=test_command")
            parts.append(f"status={item.status}")
            if item.exit_code is not None:
                parts.append(f"exit_code={item.exit_code}")
            if item.error_type:
                parts.append(f"error_type={item.error_type}")
            if item.benign_probe_exit:
                parts.append("note=benign_posix_exit1_probe")
            elif item.recovered_by_later_call:
                parts.append("note=recovered_by_later_call")
            elif item.status == "error":
                parts.append("note=UNRESOLVED_ERROR")
            headers.append(" ".join(parts))

        non_empty_indices = [i for i, item in enumerate(self._items) if item.redacted_excerpt]
        fixed_overhead = (
            len(open_tag)
            + len(close_tag)
            + 2
            + sum(len(h) + 1 for h in headers)
            + len(non_empty_indices) * 4
        )
        avail_excerpt = max(0, cap - fixed_overhead)
        lengths = [len(self._items[i].redacted_excerpt) for i in non_empty_indices]
        item_caps: dict[int, int] = {}
        if sum(lengths) <= avail_excerpt:
            for i in non_empty_indices:
                item_caps[i] = len(self._items[i].redacted_excerpt)
        else:
            rem_budget = avail_excerpt
            rem_count = len(non_empty_indices)
            for i in sorted(
                non_empty_indices, key=lambda idx: len(self._items[idx].redacted_excerpt)
            ):
                share = rem_budget // rem_count if rem_count > 0 else 0
                actual = min(len(self._items[i].redacted_excerpt), share)
                item_caps[i] = actual
                rem_budget -= actual
                rem_count -= 1

        lines: list[str] = [open_tag]
        for idx, item in enumerate(self._items):
            lines.append(headers[idx])
            budget_i = item_caps.get(idx, 0)
            if item.redacted_excerpt and budget_i > 0:
                clipped = _elide_head_tail(item.redacted_excerpt, budget_i)
                if clipped:
                    lines.append(f"  {clipped}")
        lines.append(close_tag)

        rendered = "\n".join(lines)
        if len(rendered) <= cap:
            return rendered

        # Tight-cap fallback when headers alone approach `cap`.
        suffix = f"\n{close_tag}"
        if cap <= len(suffix) + 4:
            return rendered[:cap]
        return f"{rendered[: cap - len(suffix)]}{suffix}"

    def clear_excerpts(self) -> None:
        """Zero out `redacted_excerpt` strings after foreground turn settlement."""
        for item in self._items:
            item.redacted_excerpt = ""

    def snapshot(self) -> EvidenceLedger:
        """Deep immutable-safe copy for `async_audit` background worker handoff."""
        clone = EvidenceLedger()
        clone._total_calls = self._total_calls
        clone._items = [replace(item) for item in self._items]
        return clone

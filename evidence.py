"""Bounded, secret-redacted Evidence Ledger and prompt normalizer for hermes-reflexion.

Captures normalized tool-execution evidence per active turn in memory without
persisting raw tool outputs to disk or logs. Enforces capture-time local
credential scrubbing (`agent.redact.redact_sensitive_text` + pure-stdlib
fallback) and parent-bridged `ctx.redact_text` under `plugins.isolation: host`.
"""

from __future__ import annotations

import contextlib
import json
import os
import posixpath
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Final

try:
    from .constants import (
        BENIGN_EXIT1_COMMANDS,
        MAX_EVIDENCE_EXCERPT_CHARS,
        MAX_EVIDENCE_ITEMS_PER_TURN,
        MAX_TOTAL_EVIDENCE_PROMPT_CHARS,
        TEST_RUNNER_PREFIXES,
    )
except ImportError:
    from constants import (  # type: ignore[no-redef]
        BENIGN_EXIT1_COMMANDS,
        MAX_EVIDENCE_EXCERPT_CHARS,
        MAX_EVIDENCE_ITEMS_PER_TURN,
        MAX_TOTAL_EVIDENCE_PROMPT_CHARS,
        TEST_RUNNER_PREFIXES,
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
    "elide_head_tail",
    "escape_prompt_xml_tags",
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
_FALLBACK_AIZA_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")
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
# Structural prompt XML tag neutralization
# ---------------------------------------------------------------------------

_PROMPT_XML_CANDIDATE_RE: Final[re.Pattern[str]] = re.compile(r"<[^<>]*>?")
_STRUCTURAL_PROMPT_TAG_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*/?\s*(?:"
    r"user_prompt|prompt_constraints|tier1_observations"
    r"|evidence_ledger(?:_digest)?|candidate_response"
    r"|original_response|flagged_issues|previous_gate_rejection"
    r")\b",
    re.IGNORECASE,
)
_UNSAFE_HEADER_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9_.:/-]+")

# ---------------------------------------------------------------------------
# Multimodal & structural prompt constraint patterns
# ---------------------------------------------------------------------------

_TEXT_PART_TYPES = frozenset({"text", "input_text", "output_text"})
_ATTACHMENT_KEYS = ("image_url", "input_image", "audio", "input_audio", "file", "input_file", "video")

# Strip fenced code blocks, markdown blockquotes, and inline code spans before json_only detection.
_PROMPT_FENCED_BLOCK_RE = re.compile(r"(?:`{3,}[\s\S]*?`{3,}|~{3,}[\s\S]*?~{3,})")
_PROMPT_BLOCKQUOTE_LINE_RE = re.compile(r"(?m)^[ \t]*>.*$")
_PROMPT_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")

# Reject `.json` file suffixes (`package.json`) and attribute lookups (`json.loads`).
_JSON_TOKEN = r"(?<![.\w/-])json(?![\w-]|\.[A-Za-z0-9_])"
_JSON_ONLY_CONTINUATION_GUARD = (
    r"(?!\s+(?:"
    r"when|if|for|on|in|unless|because|while|after|before|until|with|to|from|by"
    r"|supports?|allows?|accepts?|works?|applies|requires?|contains?|includes?|uses?"
    r"|has|have|is|was|are|were"
    r")\b)"
)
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
        rf"\s*(?:valid\s+|strict\s+|raw\s+|pure\s+)*{_JSON_TOKEN}\s+only\b{_JSON_ONLY_CONTINUATION_GUARD}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?:"
        rf"\b(?:no\s+(?:prose|explanation|markdown|commentary|extra\s+text)"
        rf"|without\s+(?:any\s+)?(?:prose|explanation|markdown|code\s+fences?))\b"
        rf"[^\n.!?]{{0,64}}?{_JSON_TOKEN}"
        rf"|{_JSON_TOKEN}(?:\s+(?:object|array|output|response|only))?[^\n.!?]{{0,64}}?"
        rf"\b(?:no\s+(?:prose|explanation|markdown|commentary|extra\s+text)"
        rf"|without\s+(?:any\s+)?(?:prose|explanation|markdown|code\s+fences?))\b"
        rf")",
        re.IGNORECASE,
    ),
)
_JSON_CLAUSE_INTERROGATIVE_OR_CODE_RE = re.compile(
    r"\b(?:"
    r"why|how|when|where|whether"
    r"|write|implement|build|create|fix|debug|refactor|mock|stub"
    r"|bug|issue|crash(?:es|ed)?|fail(?:s|ed)?"
    r")\b",
    re.IGNORECASE,
)
_JSON_CLAUSE_THIRD_PERSON_SUBJECT_RE = re.compile(
    r"\b(?:"
    r"endpoint|function|method|handler|api|server|service|client|parser|route|webhook"
    r"|script|tool|code|class|module|library|system|app|it|that|which|who|does|did|doesn't|didn't"
    r")\s+(?:(?:will|would|can|could|should|must|might|may|always|never|only|also|still|to)\s+)*$",
    re.IGNORECASE,
)
_JSON_CLAUSE_TRAILING_PREDICATE_RE = re.compile(
    r"^\s*\b(?:crashes|fails|breaks|throws|raises|causes|is|was|are|were|supports?|allows?)\b",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Tool result & shell command classification patterns
# ---------------------------------------------------------------------------

_SHELL_EXEC_TOOLS: Final[frozenset[str]] = frozenset({
    "terminal",
    "bash",
    "sh",
    "zsh",
    "execute_code",
    "run_command",
    "shell",
})
_MUTATING_FILE_TOOLS: Final[frozenset[str]] = frozenset({
    "write_file",
    "patch",
    "edit_file",
    "replace_in_file",
    "append_file",
    "create_file",
    "delete_file",
})
_FILE_PATH_ARG_KEYS: Final[tuple[str, ...]] = (
    "path",
    "file_path",
    "filepath",
    "target_file",
    "filename",
    "file",
)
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
_LEADING_ENV_BIN_RE = re.compile(
    r"^\s*(?:\S*/)?env\s+"
    r"(?:(?:-i|-0|-v|-S|--ignore-environment|--|(?:-(?:u|C)|--(?:unset|chdir))(?:=|\s+)\S+)\s+)*"
)
_LEADING_ENV_ASSIGN_RE = re.compile(
    r"^\s*(?:[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|\S*)\s+)+"
)
_SHELL_WRAPPER_RE = re.compile(
    r"^\s*(?:\S*/)?(?:ba|z|da|k)?sh\s+-[A-Za-z]*c\s+(['\"])([\s\S]+)\1\s*$"
)
_RUNNER_WRAPPER_RE = re.compile(
    r"^(?:\S*/)?(?:"
    r"(?:uv|poetry|pipenv)\s+run"
    r"(?:\s+(?:(?:--(?:python|package|extra|group|with|directory|project|env-file|index|default-index)|-p)"
    r"\s+\S+|--?[A-Za-z0-9][A-Za-z0-9_-]*(?:=(?:'[^']*'|\"[^\"]*\"|\S+))?))*"
    r"(?:\s+--)?"
    r"|npx(?:\s+(?:--no-install|-y|--yes|--package(?:=|\s+)\S+))*"
    r"|bunx(?:\s+--bun)*"
    r")\s+"
)
_PYTHON_M_RUNNER_RE = re.compile(
    r"^(?:python(?:\d+(?:\.\d+)*)?|pypy3?)\s+"
    r"(?:-[A-Za-z0-9.]+\s+)*-m\s+([A-Za-z0-9_.-]+)(?P<rest>(?:\s+[\s\S]*)?)$"
)
_PURE_SETUP_CMD_RE = re.compile(
    r"^(?:"
    r":|true"
    r"|(?:cd|pushd|popd)(?:\s+(?:'[^']*'|\"[^\"]*\"|[^;&|\n]+))?"
    r"|export(?:\s+[A-Za-z_][A-Za-z0-9_]*(?:=(?:'[^']*'|\"[^\"]*\"|\S*))?)+"
    r")\s*$"
)
_SET_ERREXIT_RE = re.compile(
    r"^\s*set\s+(?:-[A-Za-z]*e[A-Za-z]*|-o\s+errexit)\b"
)
_META_INFO_FLAGS = frozenset({"--version", "-V", "--help", "-h"})
_PYTHON_TEST_MODULES: Final[dict[str, str]] = {
    "pytest": "pytest",
    "py.test": "pytest",
    "unittest": "unittest",
    "mypy": "mypy",
    "ruff": "ruff",
}
_PREFIX_TO_FAMILY: Final[dict[str, str]] = {
    "pytest": "pytest",
    "python -m pytest": "pytest",
    "python3 -m pytest": "pytest",
    "cargo test": "cargo_test",
    "npm test": "npm_test",
    "pnpm test": "pnpm_test",
    "yarn test": "yarn_test",
    "go test": "go_test",
    "ruff": "ruff",
    "mypy": "mypy",
    "tsc": "tsc",
    "scripts/run_tests.sh": "run_tests.sh",
}
_INTERPRETER_EXES = frozenset({"python", "python2", "python3", "node", "ruby", "perl", "bash", "sh", "zsh"})
_TWO_ARG_GIT_FLAGS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
_SUBCOMMAND_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

_PRE_REDACT_HALF_WINDOW = MAX_EVIDENCE_EXCERPT_CHARS * 4
_ELISION_MARKER = "\n...[elided]...\n"


def _is_invisible_tag_char(ch: str) -> bool:
    cp = ord(ch)
    if 0xFE00 <= cp <= 0xFE0F or 0xE0100 <= cp <= 0xE01EF:
        return True
    if cp < 0x20 and ch not in "\t\n\r":
        return True
    if 0x7F <= cp <= 0x9F:
        return True
    return unicodedata.category(ch) == "Cf"


_OPEN_GUIL: Final[str] = "\u2039"
_CLOSE_GUIL: Final[str] = "\u203a"


def escape_prompt_xml_tags(text: str) -> str:
    """Neutralize structural prompt XML tags while preserving normal `<`/`>` in code/math/JSON."""
    if not isinstance(text, str) or "<" not in text:
        return text if isinstance(text, str) else ""

    def _replace(match: re.Match[str]) -> str:
        span = match.group(0)
        has_close = span.endswith(">")
        inner = span[1:-1] if has_close else span[1:]
        probe_chars: list[str] = []
        for ch in inner:
            if _is_invisible_tag_char(ch):
                continue
            if ch.isspace():
                if probe_chars and probe_chars[-1] != " ":
                    probe_chars.append(" ")
                continue
            probe_chars.append(ch)
            if len(probe_chars) >= 48:
                break
        if _STRUCTURAL_PROMPT_TAG_RE.match("".join(probe_chars)) is None:
            return span
        return f"{_OPEN_GUIL}{inner}{_CLOSE_GUIL}" if has_close else f"{_OPEN_GUIL}{inner}"

    return _PROMPT_XML_CANDIDATE_RE.sub(_replace, text)


def _sanitize_header_token(raw: Any, *, max_len: int = 64) -> str:
    if raw is None:
        return ""
    cleaned = _UNSAFE_HEADER_TOKEN_RE.sub("_", str(raw).strip()).strip("_")
    return cleaned[:max_len]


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
    out = _FALLBACK_AIZA_RE.sub("«redacted:AIza…»", out)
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
    """Scrub credentials via parent-bridged `ctx.redact_text` first (`P1-A`), then local fallback."""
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
        with contextlib.suppress(Exception):
            bridged = redact_fn(raw, force=force)
            if isinstance(bridged, str):
                return local_redact(bridged, force=True) if force else bridged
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
    stripped = _PROMPT_FENCED_BLOCK_RE.sub(" ", text)
    stripped = _PROMPT_BLOCKQUOTE_LINE_RE.sub(" ", stripped)
    stripped = _PROMPT_INLINE_CODE_RE.sub(" ", stripped)
    if "json" not in stripped.lower():
        return False

    for clause in re.split(r"[.!?\n]+", stripped):
        clean_clause = clause.strip()
        if not clean_clause or "json" not in clean_clause.lower():
            continue
        for idx, pattern in enumerate(_JSON_ONLY_PATTERNS):
            for match in pattern.finditer(clean_clause):
                prefix = clean_clause[: match.start()]
                suffix = clean_clause[match.end() :]
                if _JSON_CLAUSE_INTERROGATIVE_OR_CODE_RE.search(prefix):
                    continue
                if _JSON_CLAUSE_THIRD_PERSON_SUBJECT_RE.search(prefix):
                    continue
                if _JSON_CLAUSE_TRAILING_PREDICATE_RE.search(suffix):
                    continue
                # For pattern 4 ("without code fences / markdown"), require either "no prose/explanation"
                # or an explicit output verb when "without code fences" could describe parser input.
                if (
                    idx == 3
                    and "no prose" not in match.group(0).lower()
                    and "no explanation" not in match.group(0).lower()
                    and "no commentary" not in match.group(0).lower()
                    and "no extra text" not in match.group(0).lower()
                    and not re.search(
                        r"\b(?:return|respond|reply|output|emit|produce|provide|answer|format)\b",
                        clean_clause,
                        re.IGNORECASE,
                    )
                ):
                    continue
                return True
    return False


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
    recovery_key: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        self.tool_name = _sanitize_header_token(self.tool_name) or "unknown"
        self.status = _sanitize_header_token(self.status) or "unknown"
        if self.error_type is not None:
            clean_err = _sanitize_header_token(self.error_type)
            self.error_type = clean_err or None


def elide_head_tail(text: str, max_chars: int, *, head_ratio: float = 0.5) -> str:
    """Elide middle of `text` to at most `max_chars` without splitting `«redacted…»` sentinels."""
    if max_chars <= 0 or not text:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= len(_ELISION_MARKER) + 4:
        return text[:max_chars]

    clamped_ratio = min(0.9, max(0.1, float(head_ratio)))
    budget = max_chars - len(_ELISION_MARKER)
    head_end = int(budget * clamped_ratio)
    tail_len = budget - head_end
    tail_start = len(text) - tail_len

    # Avoid slicing inside an open `«...»` redaction sentinel at the head cut.
    last_open = text.rfind("«", 0, head_end)
    if last_open != -1 and text.find("»", last_open, head_end) == -1:
        head_end = last_open

    # Avoid slicing inside an open `«...»` redaction sentinel at the tail cut.
    first_close = text.find("»", tail_start)
    if first_close != -1 and text.find("«", tail_start, first_close) == -1:
        tail_start = first_close + 1

    return f"{text[:head_end]}{_ELISION_MARKER}{text[tail_start:]}"[:max_chars]


_elide_head_tail = elide_head_tail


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
    return elide_head_tail(redacted, max_chars)


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if re.fullmatch(r"-?\d+", stripped):
            with contextlib.suppress(ValueError):
                return int(stripped)
    return None


def _is_explicit_ok_status(explicit_status: str | None) -> bool:
    if explicit_status is None:
        return False
    return str(explicit_status).strip().lower() in {"ok", "success", "succeeded", "completed"}


def _extract_exit_code(
    parsed_dict: Mapping[str, Any] | None,
    text: str,
    *,
    allow_prose_scan: bool = False,
) -> int | None:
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

    if allow_prose_scan and text:
        for pattern in _EXIT_CODE_TEXT_PATTERNS:
            match = pattern.search(text)
            if match is not None:
                with contextlib.suppress(ValueError):
                    return int(match.group(1))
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
        with contextlib.suppress(Exception):
            loaded = json.loads(raw_text)
            if isinstance(loaded, Mapping):
                diag_parts = [
                    str(loaded.get(k))
                    for k in ("stderr", "output", "stdout", "error", "message")
                    if isinstance(loaded.get(k), str) and loaded.get(k)
                ]
                return loaded, raw_text, "\n".join(diag_parts) if diag_parts else raw_text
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


def _coerce_args_mapping(args: Mapping[str, Any] | str | None) -> Mapping[str, Any] | None:
    if isinstance(args, Mapping):
        return args
    if isinstance(args, str) and args.lstrip().startswith("{"):
        with contextlib.suppress(Exception):
            loaded = json.loads(args)
            if isinstance(loaded, Mapping):
                return loaded
    return None


def _extract_command_string(tool_name: str, args: Mapping[str, Any] | str | None) -> str:
    mapping = _coerce_args_mapping(args)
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


def _strip_outer_subshell(cmd: str) -> str:
    """Strip balanced outer `( ... )` subshell grouping while respecting quotes."""
    cur = cmd.strip()
    while len(cur) >= 2 and cur[0] == "(" and cur[-1] == ")":
        depth = 0
        quote: str | None = None
        escaped = False
        matched_end = -1
        for idx, ch in enumerate(cur):
            if escaped:
                escaped = False
                continue
            if ch == "\\" and quote != "'":
                escaped = True
                continue
            if quote is not None:
                if ch == quote:
                    quote = None
                continue
            if ch in {"'", '"'}:
                quote = ch
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    matched_end = idx
                    break
        if matched_end == len(cur) - 1:
            cur = cur[1:-1].strip()
        else:
            break
    return cur


def _strip_command_prefixes(cmd: str) -> str:
    cur = cmd.strip()
    if not cur:
        return ""

    for _ in range(6):
        prev = cur
        cur = _strip_outer_subshell(cur)
        wrapped = _SHELL_WRAPPER_RE.match(cur)
        if wrapped is not None:
            cur = wrapped.group(2).strip()
        cur = _LEADING_CD_RE.sub("", cur)
        cur = _LEADING_EXPORT_RE.sub("", cur)
        cur = _LEADING_ENV_BIN_RE.sub("", cur)
        cur = _LEADING_ENV_ASSIGN_RE.sub("", cur)
        cur = _RUNNER_WRAPPER_RE.sub("", cur)
        cur = cur.lstrip()
        if cur == prev:
            break

    return cur.removeprefix("./")


def _scan_shell_tokens(cmd: str, *, mode: str) -> list[tuple[str, str]]:
    """Quote- and subshell-aware splitter for `control` (`;`, `\\n`, `&&`, `||`) or `pipe` (`|`)."""
    items: list[tuple[str, str]] = []
    buf: list[str] = []
    pending_op = ""
    quote: str | None = None
    escaped = False
    paren_depth = 0
    i, n = 0, len(cmd)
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
        if ch == "(":
            paren_depth += 1
        elif ch == ")" and paren_depth > 0:
            paren_depth -= 1
        elif paren_depth == 0:
            if mode == "control":
                if ch in {";", "\n"}:
                    if seg := "".join(buf).strip():
                        items.append((pending_op, seg))
                        pending_op = ";"
                    buf = []
                    i += 1
                    continue
                if ch in {"&", "|"} and i + 1 < n and cmd[i + 1] == ch:
                    if seg := "".join(buf).strip():
                        items.append((pending_op, seg))
                        pending_op = ch * 2
                    buf = []
                    i += 2
                    continue
            elif ch == "|":
                if i + 1 < n and cmd[i + 1] == "|":
                    buf.append("||")
                    i += 2
                    continue
                if seg := "".join(buf).strip():
                    items.append(("|", seg))
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    if tail := "".join(buf).strip():
        items.append((pending_op, tail))
    return items


def _split_shell_control_ops(cmd: str) -> list[tuple[str, str]]:
    return _scan_shell_tokens(cmd, mode="control")


def _matches_prefix_boundary(candidate: str, prefix: str) -> bool:
    if not candidate.startswith(prefix):
        return False
    if len(candidate) == len(prefix):
        return True
    return candidate[len(prefix)] in {" ", "\t", "\n"}


def _extract_non_flag_targets(tail_args: str) -> tuple[str, ...]:
    tokens = [tok.strip("'\"") for tok in tail_args.split() if tok.strip("'\"")]
    if tokens and all(tok in _META_INFO_FLAGS for tok in tokens):
        return ("__meta_only__",)
    targets: list[str] = []
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        if tok in {"-k", "-m", "-c", "-o", "--config", "--rootdir"}:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        norm = posixpath.normpath(tok.replace("\\", "/")).removeprefix("./")
        if norm and norm != ".":
            targets.append(norm)
    return tuple(targets[:4])


def _classify_single_test_segment(raw_seg: str) -> tuple[str, tuple[str, ...]] | None:
    seg = _strip_command_prefixes(raw_seg)
    if not seg:
        return None

    tokens = seg.split(None, 1)
    first_tok = tokens[0]
    rest = f" {tokens[1]}" if len(tokens) > 1 else ""
    base_first = first_tok.rsplit("/", 1)[-1] if "/" in first_tok else first_tok
    base_seg = f"{base_first}{rest}"

    if "/" in first_tok and first_tok.endswith("/scripts/run_tests.sh"):
        targets = _extract_non_flag_targets(rest)
        return None if targets == ("__meta_only__",) else ("run_tests.sh", targets)

    py_m = _PYTHON_M_RUNNER_RE.match(base_seg)
    if py_m is not None:
        mod_name = py_m.group(1).lower()
        family = _PYTHON_TEST_MODULES.get(mod_name)
        if family is not None:
            targets = _extract_non_flag_targets(py_m.group("rest") or "")
            return None if targets == ("__meta_only__",) else (family, targets)

    for candidate in (seg, base_seg):
        for prefix in TEST_RUNNER_PREFIXES:
            if _matches_prefix_boundary(candidate, prefix):
                tail = candidate[len(prefix) :]
                targets = _extract_non_flag_targets(tail)
                if targets == ("__meta_only__",):
                    return None
                family = _PREFIX_TO_FAMILY.get(prefix, prefix)
                return (family, targets)
    return None


def _extract_test_runner_info(command: str) -> tuple[str, tuple[str, ...]] | None:
    if not command:
        return None
    cleaned = _strip_command_prefixes(command)
    candidates = [cleaned, *(seg for _, seg in _split_shell_control_ops(cleaned))]
    for seg in candidates:
        info = _classify_single_test_segment(seg)
        if info is not None:
            return info
        unwrapped = _strip_outer_subshell(seg.strip())
        if unwrapped != seg.strip():
            nested = _extract_test_runner_info(unwrapped)
            if nested is not None:
                return nested
    return None


def _is_test_command(command: str) -> bool:
    return _extract_test_runner_info(command) is not None


def _is_git_diff_quiet(seg: str) -> bool:
    tokens = seg.split()
    if not tokens:
        return False
    exe = tokens[0].rsplit("/", 1)[-1]
    if exe != "git":
        return False
    return "diff" in tokens[1:] and ("--quiet" in tokens[1:] or "--exit-code" in tokens[1:])


def _split_top_level_pipes(cmd: str) -> list[str]:
    """Split shell single-pipe `|` stages outside quotes and subshells (ignoring `||`)."""
    return [seg for _, seg in _scan_shell_tokens(cmd, mode="pipe")]


def _is_pure_setup_segment(seg: str) -> bool:
    stripped = seg.strip()
    if not stripped:
        return True
    return _PURE_SETUP_CMD_RE.match(stripped) is not None


def _classify_exit1_expr(expr: str) -> tuple[bool, bool]:
    """Return `(can_exit1_unbenign, can_exit1_benign)` across `;`, `&&`, and `||` control flow."""
    stripped = _strip_outer_subshell(expr.strip())
    wrapped = _SHELL_WRAPPER_RE.match(stripped)
    if wrapped is not None:
        stripped = wrapped.group(2).strip()
    if not stripped:
        return (False, False)

    ops = _split_shell_control_ops(stripped)
    if not ops:
        return (False, False)

    if len(ops) == 1:
        only_seg = ops[0][1].strip()
        unwrapped = _strip_outer_subshell(only_seg)
        if unwrapped != only_seg:
            return _classify_exit1_expr(unwrapped)
        if _is_pure_setup_segment(only_seg):
            return (False, False)
        cleaned_seg = _strip_command_prefixes(only_seg)
        if not cleaned_seg:
            return (False, False)
        if cleaned_seg != only_seg and any(tok in cleaned_seg for tok in ("&&", "||", ";", "\n")):
            return _classify_exit1_expr(cleaned_seg)
        pipe_stages = _split_top_level_pipes(cleaned_seg)
        exit_stage = _strip_command_prefixes(pipe_stages[-1] if pipe_stages else cleaned_seg)
        if not exit_stage:
            return (False, False)
        if _is_git_diff_quiet(exit_stage):
            return (False, True)
        tokens = exit_stage.split(None, 1)
        if not tokens:
            return (False, False)
        exe = tokens[0].rsplit("/", 1)[-1]
        if exe in BENIGN_EXIT1_COMMANDS:
            return (False, True)
        return (True, False)

    errexit = False
    unbenign = False
    benign = False
    for idx, (op, seg) in enumerate(ops):
        if _SET_ERREXIT_RE.match(seg):
            errexit = True
            seg_state = (False, False)
        else:
            seg_state = _classify_exit1_expr(seg)

        if idx == 0:
            unbenign, benign = seg_state
        elif op == ";":
            if errexit:
                unbenign = unbenign or seg_state[0]
                benign = benign or seg_state[1]
            else:
                unbenign, benign = seg_state
        elif op == "&&":
            unbenign = unbenign or seg_state[0]
            benign = benign or seg_state[1]
        elif op == "||":
            # In `L || R`, `L` exiting non-zero enters `R`; only `R` determines a final exit code 1.
            unbenign, benign = seg_state

    return (unbenign, benign)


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

    unbenign, benign = _classify_exit1_expr(command)
    return bool(benign and not unbenign)


def _extract_shell_primary_exe_and_subcmd(command: str) -> tuple[str, str]:
    ops = _split_shell_control_ops(_strip_command_prefixes(command))
    active_seg = ""
    for _, seg in reversed(ops):
        if not _is_pure_setup_segment(seg):
            active_seg = _strip_command_prefixes(seg)
            break
    if not active_seg:
        active_seg = _strip_command_prefixes(command)
    if not active_seg:
        return ("", "")

    pipe_stages = _split_top_level_pipes(active_seg)
    stage = _strip_command_prefixes(pipe_stages[-1] if pipe_stages else active_seg)
    tokens = [tok.strip("'\"") for tok in stage.split() if tok.strip("'\"")]
    if not tokens:
        return ("", "")

    exe = tokens[0].rsplit("/", 1)[-1].lower()
    base_interp = re.sub(r"\d+(?:\.\d+)*$", "", exe)
    is_interp = exe in _INTERPRETER_EXES or base_interp in {"python", "pypy"}

    idx = 1
    while idx < len(tokens):
        tok = tokens[idx]
        if exe == "git" and tok in _TWO_ARG_GIT_FLAGS:
            idx += 2
            continue
        if is_interp and tok == "-m" and idx + 1 < len(tokens):
            return (exe, tokens[idx + 1].lower())
        if is_interp and tok == "-c":
            return (exe, "-c")
        if tok.startswith("-"):
            idx += 1
            continue
        if is_interp:
            return (exe, tok.rsplit("/", 1)[-1].lower())
        if _SUBCOMMAND_TOKEN_RE.match(tok):
            return (exe, tok.lower())
        return (exe, "")
    return (exe, "")


def _compute_recovery_key(
    clean_tool: str,
    args: Mapping[str, Any] | str | None,
    command_str: str,
    test_info: tuple[str, tuple[str, ...]] | None,
) -> tuple[str, ...]:
    if test_info is not None:
        family, targets = test_info
        return ("test", family, *targets)

    lower_tool = clean_tool.lower()
    if lower_tool in _MUTATING_FILE_TOOLS:
        mapping = _coerce_args_mapping(args)
        if mapping is not None:
            for key in _FILE_PATH_ARG_KEYS:
                raw_path = mapping.get(key)
                if isinstance(raw_path, str) and raw_path.strip():
                    norm = posixpath.normpath(raw_path.strip().replace("\\", "/")).removeprefix("./")
                    if norm:
                        return ("file_mut", norm)
        return ("tool", clean_tool)

    if command_str:
        exe, subcmd = _extract_shell_primary_exe_and_subcmd(command_str)
        if exe:
            return ("shell", clean_tool, exe, subcmd)

    return ("tool", clean_tool)


def _recovery_keys_match(prev_key: tuple[str, ...], curr_key: tuple[str, ...]) -> bool:
    if not prev_key or not curr_key or prev_key[0] != curr_key[0]:
        return False
    kind = curr_key[0]
    if kind == "test":
        if len(prev_key) < 2 or len(curr_key) < 2 or prev_key[1] != curr_key[1]:
            return False
        prev_targets = prev_key[2:]
        curr_targets = curr_key[2:]
        if not curr_targets:
            return True
        if prev_targets == curr_targets:
            return True
        if not prev_targets:
            return False
        return all(
            any(pt == ct or pt.startswith(f"{ct.rstrip('/')}/") for ct in curr_targets)
            for pt in prev_targets
        )
    return prev_key == curr_key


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
        raw_tool = str(tool_name or "unknown").strip() or "unknown"
        clean_tool = _sanitize_header_token(raw_tool) or "unknown"
        safe_duration = (
            0 if isinstance(duration_ms, bool) or duration_ms is None else max(0, int(duration_ms))
        )

        parsed_dict, full_text, diag_text = _parse_tool_result(result)
        allow_prose_exit = (
            clean_tool.lower() in _SHELL_EXEC_TOOLS and not _is_explicit_ok_status(status)
        )
        exit_code = _extract_exit_code(
            parsed_dict,
            full_text,
            allow_prose_scan=allow_prose_exit,
        )
        effective_error_type = error_type
        if effective_error_type is None and isinstance(parsed_dict, Mapping):
            raw_et = parsed_dict.get("error_type")
            if isinstance(raw_et, str) and raw_et.strip():
                effective_error_type = raw_et.strip()[:64]
        if effective_error_type is not None:
            effective_error_type = _sanitize_header_token(effective_error_type) or None

        effective_status = _normalize_status(
            status, parsed_dict, full_text, exit_code, effective_error_type
        )
        command_str = _extract_command_string(raw_tool, args)
        test_info = _extract_test_runner_info(command_str)
        is_test_cmd = test_info is not None
        benign_probe = _is_benign_probe_exit(command_str, exit_code, parsed_dict, diag_text)
        rec_key = _compute_recovery_key(clean_tool, args, command_str, test_info)

        # Scoped retry-recovery tracking (P1-2): mark prior unrecovered errors matching `rec_key`
        # as recovered when a later non-benign call succeeds.
        if effective_status == "ok" and not benign_probe:
            test_recovered_ok = is_test_cmd and (exit_code == 0 or exit_code is None)
            for prev in self._items:
                if (
                    prev.status == "error"
                    and not prev.benign_probe_exit
                    and not prev.recovered_by_later_call
                ):
                    if prev.is_test_command:
                        if test_recovered_ok and _recovery_keys_match(prev.recovery_key, rec_key):
                            prev.recovered_by_later_call = True
                    elif not is_test_cmd and _recovery_keys_match(prev.recovery_key, rec_key):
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
            recovery_key=rec_key,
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
            safe_tool = _sanitize_header_token(item.tool_name) or "unknown"
            safe_status = _sanitize_header_token(item.status) or "unknown"
            parts = [f"[#{item.call_index}] tool={safe_tool}"]
            if item.is_test_command:
                parts.append("kind=test_command")
            parts.append(f"status={safe_status}")
            if item.exit_code is not None:
                parts.append(f"exit_code={item.exit_code}")
            if item.error_type:
                safe_err = _sanitize_header_token(item.error_type)
                if safe_err:
                    parts.append(f"error_type={safe_err}")
            if item.benign_probe_exit:
                parts.append("note=benign_posix_exit1_probe")
            elif item.recovered_by_later_call:
                parts.append("note=recovered_by_later_call")
            elif item.status == "error":
                parts.append("note=UNRESOLVED_ERROR")
            headers.append(" ".join(parts))

        non_empty_indices = [i for i, item in enumerate(self._items) if item.redacted_excerpt]
        indent_overhead = sum(
            min(128, (self._items[i].redacted_excerpt.count("\n") + 1) * 2 + 2)
            for i in non_empty_indices
        )
        fixed_overhead = (
            len(open_tag)
            + len(close_tag)
            + 2
            + sum(len(h) + 1 for h in headers)
            + indent_overhead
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
                clipped = escape_prompt_xml_tags(elide_head_tail(item.redacted_excerpt, budget_i))
                if clipped:
                    lines.append("\n".join(f"  {ln}" for ln in clipped.splitlines()))
        lines.append(close_tag)

        rendered = "\n".join(lines)
        if len(rendered) <= cap:
            return rendered

        # Tight-cap fallback when headers alone approach `cap`, without splitting `«redacted…»`.
        suffix = f"\n{close_tag}"
        if cap <= len(suffix) + 4:
            return rendered[:cap]
        cut = cap - len(suffix)
        last_open = rendered.rfind("«", 0, cut)
        if last_open != -1 and rendered.find("»", last_open, cut) == -1:
            cut = last_open
        return f"{rendered[:cut]}{suffix}"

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

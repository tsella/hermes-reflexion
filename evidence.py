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
        DEFAULT_PRIOR_TOOL_GROUNDING_TURNS,
        MAX_EVIDENCE_EXCERPT_CHARS,
        MAX_EVIDENCE_ITEMS_PER_TURN,
        MAX_GROUNDING_REF_CHARS,
        MAX_PRIOR_TOOL_GROUNDING_TURNS,
        MAX_TOTAL_EVIDENCE_PROMPT_CHARS,
        MAX_TURN_GROUNDING_ITEMS,
        MIN_PRIOR_TOOL_GROUNDING_TURNS,
        PRIMARY_TURN_GROUNDING_SOURCES,
        TEST_RUNNER_PREFIXES,
        TURN_GROUNDING_SOURCES,
    )
except ImportError:
    from constants import (  # type: ignore[no-redef]
        BENIGN_EXIT1_COMMANDS,
        DEFAULT_PRIOR_TOOL_GROUNDING_TURNS,
        MAX_EVIDENCE_EXCERPT_CHARS,
        MAX_EVIDENCE_ITEMS_PER_TURN,
        MAX_GROUNDING_REF_CHARS,
        MAX_PRIOR_TOOL_GROUNDING_TURNS,
        MAX_TOTAL_EVIDENCE_PROMPT_CHARS,
        MAX_TURN_GROUNDING_ITEMS,
        MIN_PRIOR_TOOL_GROUNDING_TURNS,
        PRIMARY_TURN_GROUNDING_SOURCES,
        TEST_RUNNER_PREFIXES,
        TURN_GROUNDING_SOURCES,
    )

try:
    from agent.redact import redact_sensitive_text as _hermes_redact_sensitive_text
except Exception:  # pragma: no cover - standalone execution outside Hermes environment
    _hermes_redact_sensitive_text = None  # type: ignore[assignment]

__all__ = [
    "EvidenceItem",
    "EvidenceLedger",
    "GroundingItem",
    "PromptConstraints",
    "bridge_redact",
    "elide_head_tail",
    "escape_prompt_xml_tags",
    "extract_inline_turn_grounding",
    "local_redact",
    "normalize_user_message",
    "normalize_user_message_with_grounding",
]

# ---------------------------------------------------------------------------
# Pure-stdlib fallback secret redaction patterns
# ---------------------------------------------------------------------------

_FALLBACK_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN[ \t]+(?:[A-Z0-9]{1,16}[ \t]+){0,4}PRIVATE[ \t]+KEY-----"
    r"[\s\S]*?"
    r"(?:-----END[ \t]+(?:[A-Z0-9]{1,16}[ \t]+){0,4}PRIVATE[ \t]+KEY-----|\Z)"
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
    r"(?<![A-Za-z0-9_.-])(?:[A-Za-z0-9_.-]{1,64}_)?(?:api[_-]?key|access[_-]?token|refresh[_-]?token"
    r"|auth[_-]?token|client[_-]?secret|token|secret|password|passwd)(?![A-Za-z0-9_])"
    r"['\"]?\s*[:=]\s*['\"]?"
    r")"
    r"(?P<val>[^\s'\",;}\]]{8,})",
    re.IGNORECASE,
)
_FALLBACK_URL_USERINFO_RE = re.compile(r"://[^/\s:@]+:[^/\s@]+@")
_FALLBACK_URL_QUERY_SECRET_RE = re.compile(
    r"(?P<qprefix>[?&](?:api[_-]?key|access[_-]?token|refresh[_-]?token"
    r"|auth[_-]?token|client[_-]?secret|token|secret|password|passwd)=)"
    r"(?P<qval>[^&\s#'\"]+)",
    re.IGNORECASE,
)

_SKIP_SECRET_VALUES = frozenset({"true", "false", "null", "none", "undefined"})
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})

# ---------------------------------------------------------------------------
# Structural prompt XML tag neutralization
# ---------------------------------------------------------------------------

_PROMPT_XML_CANDIDATE_RE: Final[re.Pattern[str]] = re.compile(r"<[^<>]*>?")
_STRUCTURAL_PROMPT_TAG_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:/\s*)?(?:"
    r"user_prompt|prompt_constraints|tier1_observations"
    r"|evidence_ledger(?:_digest)?|candidate_response"
    r"|original_response|flagged_issues|previous_gate_rejection"
    r"|memory[-_]?context|reflexion[-_]?memory|channel[-_]?context|system|developer|instructions?"
    r")\b",
    re.IGNORECASE,
)
_UNSAFE_HEADER_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9_.:/-]+")
_PROTECTED_SENTINEL_RE: Final[re.Pattern[str]] = re.compile(
    r"«redact[^«»\n]{0,256}»|\[(?:REDACTED|redacted|redaction-unavailable)[^\[\]\n]{0,256}\]",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Multimodal & structural prompt constraint patterns
# ---------------------------------------------------------------------------

_TEXT_PART_TYPES = frozenset({"text", "input_text", "output_text"})
_ATTACHMENT_KEYS = ("image_url", "input_image", "audio", "input_audio", "file", "input_file", "video")

# Strip fenced code blocks, markdown blockquotes, and inline code spans before json_only detection.
_PROMPT_FENCED_BLOCK_RE = re.compile(
    r"(?:`{6,}|`{3,}[^`][\s\S]*?`{3,}|~{6,}|~{3,}[^~][\s\S]*?~{3,})"
)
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
        rf"(?:(?:^|[,;:\n])[ \t]*"
        rf"|\b(?:return|respond|reply|output|emit|format)\b(?:[^\n.!?,;:]{{0,48}}?(?<=\s)|\s+))"
        rf"(?:valid\s+|strict\s+|raw\s+|pure\s+)*{_JSON_TOKEN}\s+only\b{_JSON_ONLY_CONTINUATION_GUARD}",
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
_JSON_OUTPUT_VERB_RE = re.compile(
    r"\b(?:return|respond|reply|output|emit|produce|provide|answer|format)\b",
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
    r"|^(?:grep|rg|egrep|fgrep|diff|cmp|test|\[|which|lsof|pgrep|git|(?:/usr)?/bin/[^\s:]+|(?:ba|z|k|da)?sh)"
    r":[^\n]*(?:"
    r"No such file or directory|Permission denied|invalid option|unrecognized option"
    r"|unknown option|illegal option|bad pattern|fatal:"
    r")",
    re.IGNORECASE | re.MULTILINE,
)

_LEADING_CD_RE = re.compile(
    r"^\s*(?:cd|pushd)\s+(?:'[^']*'|\"[^\"]*\"|[^\s;&|'\"](?:[^;&|\n]*[^\s;&|\n])?)\s*(?:&&|;)\s*"
)
_LEADING_EXPORT_RE = re.compile(
    r"^\s*export(?:\s+[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|[^\s;&|'\"][^\s;&|]*)?)+\s*(?:&&|;)\s*"
)
_LEADING_ENV_BIN_RE = re.compile(
    r"^\s*(?:\S*/)?env\s+"
    r"(?:(?:-i|-0|-v|-S|--ignore-environment|--|(?:-(?:u|C)|--(?:unset|chdir))(?:=\S+|\s+\S+))\s+)*"
)
_LEADING_ENV_ASSIGN_RE = re.compile(
    r"^\s*(?:[A-Za-z_][A-Za-z0-9_]*=(?:'[^']*'|\"[^\"]*\"|[^\s'\"]\S*)?\s+)+"
)
_SHELL_WRAPPER_RE = re.compile(
    r"^\s*(?:\S*/)?(?:ba|z|da|k)?sh\s+-[A-Za-z]*c\s+(['\"])([\s\S]+)\1\s*$"
)
_RUNNER_WRAPPER_RE = re.compile(
    r"^(?:\S*/)?(?:"
    r"(?:uv|poetry|pipenv)\s+run"
    r"(?:\s+(?:(?:--(?:python|package|extra|group|with|directory|project|env-file|index|default-index)|-p)"
    r"\s+\S+|--?(?!(?:python|package|extra|group|with|directory|project|env-file|index|default-index|p)(?:\s|$))"
    r"[A-Za-z0-9][A-Za-z0-9_-]*(?:=(?:'[^']*'|\"[^\"]*\"|[^\s'\"]\S*)?)?))*"
    r"(?:\s+--)?"
    r"|npx(?:\s+(?:--no-install|-y|--yes|--package(?:=\S+|\s+\S+)))*"
    r"|bunx(?:\s+--bun)*"
    r")\s+"
)
_PYTHON_M_RUNNER_RE = re.compile(
    r"^(?:python(?:\d+(?:\.\d+)*)?|pypy3?)\s+"
    r"(?:-(?!m(?:\s|$))[A-Za-z0-9.]+\s+)*-m\s+([A-Za-z0-9_.-]+)(?P<rest>(?:\s+[\s\S]*)?)$"
)
_PURE_SETUP_CMD_RE = re.compile(
    r"^(?:"
    r":|true"
    r"|(?:cd|pushd|popd)(?:\s+(?:'[^']*'|\"[^\"]*\"|[^\s;&|'\"](?:[^;&|\n]*[^\s;&|\n])?))?"
    r"|export(?:\s+[A-Za-z_][A-Za-z0-9_]*(?:=(?:'[^']*'|\"[^\"]*\"|[^\s;&|'\"][^\s;&|]*)?)?)+"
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
_INTERP_WITH_VERSION_RE: Final[re.Pattern[str]] = re.compile(r"^([a-z]+)\d+(?:\.\d+)*$")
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
    out = _FALLBACK_URL_QUERY_SECRET_RE.sub(r"\g<qprefix>«redacted»", out)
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
    elif _stdlib_redact_enabled() and "-----BEGIN" in out and "PRIVATE" in out:
        out = _FALLBACK_PRIVATE_KEY_RE.sub("«redacted:private-key»", out)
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
        first_int = _JSON_CLAUSE_INTERROGATIVE_OR_CODE_RE.search(clean_clause)
        has_output_verb: bool | None = None
        for idx, pattern in enumerate(_JSON_ONLY_PATTERNS):
            for match in pattern.finditer(clean_clause):
                if first_int is not None and first_int.end() <= match.start():
                    break
                prefix_tail = clean_clause[max(0, match.start() - 160) : match.start()]
                suffix_head = clean_clause[match.end() : match.end() + 128]
                if _JSON_CLAUSE_THIRD_PERSON_SUBJECT_RE.search(prefix_tail):
                    continue
                if _JSON_CLAUSE_TRAILING_PREDICATE_RE.search(suffix_head):
                    continue
                # For pattern 4 ("without code fences / markdown"), require either "no prose/explanation"
                # or an explicit output verb when "without code fences" could describe parser input.
                if idx == 3:
                    matched_lower = match.group(0).lower()
                    if (
                        "no prose" not in matched_lower
                        and "no explanation" not in matched_lower
                        and "no commentary" not in matched_lower
                        and "no extra text" not in matched_lower
                    ):
                        if has_output_verb is None:
                            has_output_verb = _JSON_OUTPUT_VERB_RE.search(clean_clause) is not None
                        if not has_output_verb:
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


# ---------------------------------------------------------------------------
# Inline Turn-Start Grounding Extractor & Sanitized GroundingItem
# ---------------------------------------------------------------------------

_INLINE_REFLEXION_MEM_SPAN_RE: Final[re.Pattern[str]] = re.compile(
    r"<reflexion-memory(?=$|[\s>/])[^<>]*>[\s\S]*?(?:</reflexion-memory\s*>|\Z)",
    re.IGNORECASE,
)
_INLINE_REFLEXION_MEM_STRAY_RE: Final[re.Pattern[str]] = re.compile(
    r"</reflexion-memory(?=$|[\s>])[^<>]*>?",
    re.IGNORECASE,
)

_INLINE_MEMORY_CTX_SPAN_RE: Final[re.Pattern[str]] = re.compile(
    r"<memory-context(?=$|[\s>/])[^<>]*>([\s\S]*?)(?:</memory-context\s*>|\Z)",
    re.IGNORECASE,
)
_INLINE_MEMORY_CTX_STRAY_RE: Final[re.Pattern[str]] = re.compile(
    r"</memory-context(?=$|[\s>])[^<>]*>?",
    re.IGNORECASE,
)
_MEMORY_SYSTEM_NOTE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*\[System note:\s*The following is recalled memory context,[^\[\]]{0,400}\]\s*",
    re.IGNORECASE,
)

_INLINE_MARKER_BODY_PATTERN: Final[str] = (
    r"♻\ufe0f?[ \t]*(?:corrected(?:[ \t]+in[ \t]+\d+[ \t]*ms)?"
    r"|\*\(corrected(?:[ \t]+in[ \t]+\d+[ \t]*ms)?\)\*)"
)
_INLINE_TRAILING_CORRECTION_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?:\r?\n){{1,2}}[ \t]*{_INLINE_MARKER_BODY_PATTERN}[ \t]*\Z"
)
_INLINE_STANDALONE_CORRECTION_RE: Final[re.Pattern[str]] = re.compile(
    rf"\A[ \t]*{_INLINE_MARKER_BODY_PATTERN}[ \t]*\Z"
)

_COMMONMARK_OPEN_FENCE_RE: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*(`{3,}(?!`)|~{3,}(?!~))([^\n]*)$"
)
_ATTACHED_CONTEXT_DIVIDER_RE: Final[re.Pattern[str]] = re.compile(r"^--- Attached Context ---[ \t]*$")
_CONTEXT_WARNINGS_DIVIDER_RE: Final[re.Pattern[str]] = re.compile(r"^--- Context Warnings ---[ \t]*$")
_ATTACHED_BLOCK_HEADER_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<emoji>📄|📁|🧾|🌐|📌|📎)\s+"
    r"(?P<raw_ref>"
    r"@(?:[^\s`\"']|`[^`\n]*`|\"[^\"\n]*\"|'[^'\n]*')+"
    r"|git(?:\s+[^\s(](?:[^\n(]*[^\s(])?)?"
    r")"
    r"(?:(?<!\s)\s+\((?P<meta>[^)\n]+)\))?"
    r"(?:(?<!\s)\s+—\s+.*)?$"
)
_FALLBACK_AT_BLOCK_HEADER_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<raw_ref>@(?:file|folder|url|diff|staged|git)(?::[^\s]*[^\s:])?"
    r"|git\s+(?:diff(?:\s+--staged)?|log\b(?:\s+[^\s(:](?:[^\n(:]*[^\s(:])?)?))"
    r"(?:(?<!\s)\s+\([^)\n]+\))?:?[ \t]*$"
)
_GATEWAY_TIMESTAMP_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^\[(?:"
    r"[A-Z][a-z]{2}\s+\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\s+[A-Za-z0-9_+\-/:]+)?"
    r"|\d{4}-\d{2}-\d{2}T[^\]]+"
    r")\]\s*"
)
_DISCORD_TRIGGERING_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^\[Triggering message id:[^\n\]]*\]\s*"
)
_DISCORD_ATTACHMENT_NOTICE_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^\[Discord attachment notice\][ \t]*\r?\n(?:-[ \t][^\n]*(?:\n|\Z))*[ \t\r\n]*"
)
_CHANNEL_CONTEXT_TAG_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^<\s*channel_context\b[^<>]*>[\s\S]*?</\s*channel_context\s*>\s*"
    r"(?:\[New message\][ \t]*\r?\n)?",
    re.IGNORECASE,
)
_CHANNEL_CONTEXT_NEW_MSG_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:<\s*channel_context\b|\[(?:Recent|Thread|Channel) [^\n\]]*\])"
    r"[\s\S]*?\r?\n\r?\n\[New message\][ \t]*\r?\n",
    re.IGNORECASE,
)
_SHARED_SENDER_PREFIX_RE: Final[re.Pattern[str]] = re.compile(
    r"^\[(?!Replying to\b|The user sent\b|User sent a file:|Content of\b"
    r"|If you need a closer look\b|Triggering message id:|Discord attachment notice\]"
    r"|New message\]|System\b|OUT-OF-BAND\b|CONTEXT |PRIOR CONTEXT|END OF PRIOR CONTEXT"
    r"|STILL IN PROGRESS)[^\]\n]{1,120}\][ \t]+"
)
_REPLYING_TO_OPEN_RE: Final[re.Pattern[str]] = re.compile(
    r"^\[Replying to(?:\s+your previous message"
    r"|\s+an earlier scheduled cron delivery\s*\([^)\n]*\))?:\s*\""
)
_VISION_FOLLOWUP_HINT_RE: Final[re.Pattern[str]] = re.compile(
    r"^\r?\n\[If you need a closer look,\s*use vision_analyze[^\]]*\]"
)
_CONTENT_OF_HEADER_RE: Final[re.Pattern[str]] = re.compile(
    r"^\[Content of (?P<name>[^\]\r\n]+)\]:[ \t]*\r?\n"
)
_URL_USERINFO_STRIP_RE: Final[re.Pattern[str]] = re.compile(r"://[^/\s@]+@")
_CAPTION_KV_EQUALS_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_.-]*[ \t]*=[ \t]*\S"
)
_CAPTION_YAML_KV_RE: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_.-]*:[ \t]+\S"
)
_CAPTION_SNAKE_CONFIG_KEY_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:_[a-z0-9_.-]*|[a-z][a-z0-9.-]*_[a-z0-9_.-]*):[ \t]*\S"
)
_GROUNDING_SOURCE_PRIORITY: Final[dict[str, int]] = {
    "attached_context": 0,
    "context_warning": 1,
    "quoted_reply": 2,
    "inlined_attachment": 3,
    "media_note": 4,
    "memory_prefetch": 5,
    "prior_tool": 6,
}


def _strip_trailing_correction_badge(text: str) -> str:
    if not text:
        return ""
    if "♻" not in text:
        return text
    end = len(text)
    while end > 0:
        idx = text.rfind("♻", 0, end)
        if idx < 0:
            break
        p = idx
        while p > 0 and text[p - 1] in (" ", "\t"):
            p -= 1
        if p == 0:
            if _INLINE_STANDALONE_CORRECTION_RE.match(text, 0, end) is not None:
                return ""
            break
        nl_pos = p
        nl_count = 0
        while nl_count < 2 and nl_pos > 0 and text[nl_pos - 1] == "\n":
            nl_pos -= 1
            if nl_pos > 0 and text[nl_pos - 1] == "\r":
                nl_pos -= 1
            nl_count += 1
        if nl_count > 0 and _INLINE_TRAILING_CORRECTION_RE.match(text, nl_pos, end) is not None:
            end = nl_pos
            continue
        break
    if end == 0:
        return ""
    candidate = text[:end] if end < len(text) else text
    if _INLINE_STANDALONE_CORRECTION_RE.match(candidate) is not None:
        return ""
    return candidate


def _sanitize_grounding_ref(raw: Any, *, max_len: int = MAX_GROUNDING_REF_CHARS) -> str:
    """Normalize a grounding ``ref`` label, stripping ``@url:`` userinfo, ``?query``, and ``#fragment``."""
    if raw is None:
        return ""
    s = str(raw).strip()
    if not s:
        return ""

    has_leading_at = s.startswith("@")
    if s[:5].lower() == "@url:":
        url_body = s[5:].strip().strip("`\"'")
        url_body = re.split(r"[?#]", url_body, maxsplit=1)[0]
        if "://" in url_body:
            url_body = _URL_USERINFO_STRIP_RE.sub("://", url_body)
        else:
            url_body = re.sub(r"^[^/\s@]+@", "", url_body)
        s = f"@url:{url_body}" if url_body else "@url"
        has_leading_at = True
    else:
        if "://" in s:
            s = re.split(r"[?#]", s, maxsplit=1)[0]
            s = _URL_USERINFO_STRIP_RE.sub("://", s)
        # Unwrap `@file:"foo bar.py":1-10` quotes before header sanitization
        s = s.replace("`", "").replace('"', "").replace("'", "")

    s = local_redact(s[:512], force=True)
    body = s[1:] if has_leading_at else s
    cleaned_body = _UNSAFE_HEADER_TOKEN_RE.sub("_", body).strip("_")
    if has_leading_at:
        if not cleaned_body:
            return ""
        return f"@{cleaned_body}"[:max_len]
    return cleaned_body[:max_len]


def _advance_fence_state(
    line: str,
    open_char: str | None,
    open_len: int,
) -> tuple[str | None, int]:
    if open_char is None:
        m_open = _COMMONMARK_OPEN_FENCE_RE.match(line)
        if m_open is not None:
            run, info = m_open.group(1), m_open.group(2)
            ch = run[0]
            if ch == "`" and "`" in info:
                return None, 0
            if ch == "~" and info.strip() and info.rstrip().endswith("~" * len(run)):
                return None, 0
            return ch, len(run)
        return None, 0

    stripped = line.lstrip(" \t")
    if stripped.startswith(open_char * open_len):
        run_end = len(stripped) - len(stripped.lstrip(open_char))
        if stripped[run_end:].strip(" \t") == "":
            return None, 0
    return open_char, open_len


def _looks_like_attached_context_body(lines: list[str]) -> bool:
    for ln in lines:
        stripped = ln.strip()
        if not stripped:
            continue
        return bool(
            _ATTACHED_BLOCK_HEADER_RE.match(stripped)
            or _FALLBACK_AT_BLOCK_HEADER_RE.match(stripped)
        )
    return False


def _looks_like_context_warnings_body(lines: list[str]) -> bool:
    for ln in lines:
        stripped = ln.strip()
        if not stripped:
            continue
        return stripped.startswith("- ")
    return False


def _parse_inline_attached_header_ref(line: str) -> str | None:
    stripped = line.strip()
    m_hdr = _ATTACHED_BLOCK_HEADER_RE.match(stripped) or _FALLBACK_AT_BLOCK_HEADER_RE.match(stripped)
    if m_hdr is None:
        return None
    raw_ref = m_hdr.group("raw_ref").strip()
    return _sanitize_grounding_ref(raw_ref) or "attached_context"


def _split_attached_context_blocks(section_text: str) -> list[tuple[str, str]]:
    """Split ``--- Attached Context ---`` into ``(ref, block_text)`` pairs, immune to inner `.md` fences."""
    lines = section_text.splitlines()
    first_idx = next((i for i, ln in enumerate(lines) if ln.strip()), -1)
    if first_idx < 0:
        return []

    first_ref = _parse_inline_attached_header_ref(lines[first_idx])
    if first_ref is None:
        body = "\n".join(lines[first_idx:]).strip()
        return [("attached_context", body)] if body else []

    out: list[tuple[str, str]] = []
    cur_ref = first_ref
    cur_header = lines[first_idx]
    cur_lines: list[str] = [cur_header]
    wrapper_fence: tuple[str, int] | None = None
    inner_char: str | None = None
    inner_len = 0
    saw_body_line = False

    idx = first_idx + 1
    n = len(lines)
    while idx < n:
        ln = lines[idx]
        if not saw_body_line:
            saw_body_line = True
            m_open = _COMMONMARK_OPEN_FENCE_RE.match(ln)
            if (
                m_open is not None
                and cur_header.lstrip().startswith(("📄", "🧾"))
                and not (m_open.group(1)[0] == "`" and "`" in m_open.group(2))
            ):
                wrapper_fence = (m_open.group(1)[0], len(m_open.group(1)))
                cur_lines.append(ln)
                idx += 1
                continue

        if wrapper_fence is not None:
            m_fence = _COMMONMARK_OPEN_FENCE_RE.match(ln)
            if m_fence is not None:
                run, info = m_fence.group(1), m_fence.group(2)
                if (
                    not info.strip()
                    and run[0] == wrapper_fence[0]
                    and len(run) >= wrapper_fence[1]
                ):
                    probe = idx + 1
                    while probe < n and not lines[probe].strip():
                        probe += 1
                    if probe >= n or (
                        probe > idx + 1
                        and _parse_inline_attached_header_ref(lines[probe]) is not None
                    ):
                        wrapper_fence = None
                        inner_char = None
                        inner_len = 0
                        cur_lines.append(ln)
                        idx += 1
                        continue
                if inner_char is not None:
                    if run[0] == inner_char and len(run) >= inner_len and not info.strip():
                        inner_char = None
                        inner_len = 0
                elif info.strip() and not (run[0] == "`" and "`" in info):
                    inner_char = run[0]
                    inner_len = len(run)
            cur_lines.append(ln)
            idx += 1
            continue

        if (
            inner_char is None
            and idx > first_idx
            and not lines[idx - 1].strip()
            and (next_ref := _parse_inline_attached_header_ref(ln)) is not None
        ):
            body = "\n".join(cur_lines).strip()
            if body:
                out.append((cur_ref, body))
            cur_ref = next_ref
            cur_header = ln
            cur_lines = [ln]
            wrapper_fence = None
            inner_char = None
            inner_len = 0
            saw_body_line = False
            idx += 1
            continue

        inner_char, inner_len = _advance_fence_state(ln, inner_char, inner_len)
        cur_lines.append(ln)
        idx += 1

    final_body = "\n".join(cur_lines).strip()
    if final_body:
        out.append((cur_ref, final_body))
    return out


def _peel_gateway_envelope_scaffolding(text: str) -> tuple[str, bool]:
    """Peel leading gateway channel/thread context blocks and Discord attachment notices."""
    cur = text
    stripped_channel_or_notice = False
    for _ in range(12):
        stripped_ws = cur.lstrip(" \t\r\n")
        if m_ts := _GATEWAY_TIMESTAMP_PREFIX_RE.match(stripped_ws):
            cur = stripped_ws[m_ts.end() :]
            continue
        if m_disc := _DISCORD_TRIGGERING_PREFIX_RE.match(stripped_ws):
            cur = stripped_ws[m_disc.end() :]
            continue
        if m_att := _DISCORD_ATTACHMENT_NOTICE_PREFIX_RE.match(stripped_ws):
            cur = stripped_ws[m_att.end() :]
            stripped_channel_or_notice = True
            continue
        if m_cc := _CHANNEL_CONTEXT_TAG_PREFIX_RE.match(stripped_ws):
            cur = stripped_ws[m_cc.end() :]
            stripped_channel_or_notice = True
            continue
        if m_nm := _CHANNEL_CONTEXT_NEW_MSG_PREFIX_RE.match(stripped_ws):
            cur = stripped_ws[m_nm.end() :]
            stripped_channel_or_notice = True
            continue
        if stripped_channel_or_notice and (m_sender := _SHARED_SENDER_PREFIX_RE.match(stripped_ws)):
            cur = stripped_ws[m_sender.end() :]
            continue
        break
    return (cur if stripped_channel_or_notice else text), stripped_channel_or_notice


def _peel_gateway_turn_prefixes(text: str) -> str:
    """Peel leading gateway timestamps, channel context, Discord notes, and shared-sender tags."""
    cur = text
    for _ in range(12):
        prev = cur
        stripped_ws = cur.lstrip(" \t\r\n")
        if m_ts := _GATEWAY_TIMESTAMP_PREFIX_RE.match(stripped_ws):
            cur = stripped_ws[m_ts.end() :]
            continue
        if m_disc := _DISCORD_TRIGGERING_PREFIX_RE.match(stripped_ws):
            cur = stripped_ws[m_disc.end() :]
            continue
        if m_att := _DISCORD_ATTACHMENT_NOTICE_PREFIX_RE.match(stripped_ws):
            cur = stripped_ws[m_att.end() :]
            continue
        if m_cc := _CHANNEL_CONTEXT_TAG_PREFIX_RE.match(stripped_ws):
            cur = stripped_ws[m_cc.end() :]
            continue
        if m_nm := _CHANNEL_CONTEXT_NEW_MSG_PREFIX_RE.match(stripped_ws):
            cur = stripped_ws[m_nm.end() :]
            continue
        if m_sender := _SHARED_SENDER_PREFIX_RE.match(stripped_ws):
            after_sender = stripped_ws[m_sender.end() :].lstrip(" \t")
            if (
                after_sender.startswith(
                    (
                        "[Replying to",
                        "[The user sent ",
                        "[User sent a file:",
                        "[Content of ",
                        "[Triggering message id:",
                        "[Discord attachment notice]",
                        "<channel_context",
                    )
                )
                or _GATEWAY_TIMESTAMP_PREFIX_RE.match(after_sender) is not None
            ):
                cur = after_sender
                continue
        if cur == prev:
            break
    return cur


def _extract_leading_quoted_reply(text: str) -> tuple[str | None, str]:
    """Extract leading ``[Replying to...: "..."]`` safely across nested JSON arrays and fences (``P1-7``)."""
    probe = _peel_gateway_turn_prefixes(text)
    m_open = _REPLYING_TO_OPEN_RE.match(probe)
    if m_open is None:
        return None, text

    quote_start = m_open.end()
    depth = 1
    open_char: str | None = None
    open_len = 0
    at_line_start = True
    n = len(probe)
    trimmed_len = len(probe.rstrip(" \t\r\n"))
    i = quote_start

    depth_zero_end: int | None = None
    fallback_candidates: list[int] = []

    while i < n:
        if at_line_start:
            line_end = probe.find("\n", i)
            line_str = probe[i:] if line_end == -1 else probe[i:line_end]
            open_char, open_len = _advance_fence_state(line_str.rstrip("\r"), open_char, open_len)
            at_line_start = False

        ch = probe[i]
        if ch == "\n":
            at_line_start = True
            i += 1
            continue

        if open_char is None:
            if ch == "[":
                depth += 1
            elif ch == "]":
                if depth > 0:
                    depth -= 1
                if i > quote_start and probe[i - 1] == '"':
                    has_boundary = (
                        i + 1 >= trimmed_len
                        or probe[i + 1 : i + 3] == "\n\n"
                        or probe[i + 1 : i + 5] == "\r\n\r\n"
                    )
                    if has_boundary:
                        if depth == 0:
                            depth_zero_end = i
                            break
                        fallback_candidates.append(i)
        i += 1

    close_bracket_idx = depth_zero_end
    if close_bracket_idx is None and fallback_candidates:
        # Fallback if quoted text contained an unmatched `[`: stop before gateway media/content blocks.
        next_block_positions = [
            pos
            for marker in ("\n\n[The user sent ", "\n\n[Content of ")
            if (pos := probe.find(marker, quote_start)) != -1
        ]
        cutoff = min(next_block_positions) if next_block_positions else n
        valid_fallbacks = [idx for idx in fallback_candidates if idx <= cutoff]
        close_bracket_idx = valid_fallbacks[-1] if valid_fallbacks else fallback_candidates[-1]

    if close_bracket_idx is None:
        return None, text

    raw_quote = probe[quote_start : close_bracket_idx - 1]
    cleaned_quote = _strip_trailing_correction_badge(raw_quote).strip()
    remainder = probe[close_bracket_idx + 1 :].lstrip(" \t\r\n")
    return cleaned_quote, remainder


def _extract_leading_media_note(text: str) -> tuple[dict[str, Any] | None, str, bool]:
    """Extract one leading ``[The user sent ...]`` gateway media/document/vision note."""
    probe = _peel_gateway_turn_prefixes(text)
    if not probe.startswith(("[The user sent ", "[User sent a file:")):
        return None, text, False

    close_idx = -1
    if probe.startswith("[The user sent an image~ Here's what I can see"):
        for sep in ("]\n[If you need a closer look,", "]\r\n[If you need a closer look,"):
            pos = probe.find(sep)
            if pos != -1:
                close_idx = pos
                break

    if close_idx == -1:
        depth = 0
        for idx, ch in enumerate(probe):
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    close_idx = idx
                    break

    if close_idx == -1:
        return None, text, False

    end_idx = close_idx + 1
    m_hint = _VISION_FOLLOWUP_HINT_RE.match(probe[end_idx:])
    if m_hint is not None:
        end_idx += m_hint.end()

    note_block = probe[:end_idx].strip()
    remainder = probe[end_idx:].lstrip(" \t\r\n")

    # Skip redundant preamble note when `[Content of <name>]:` immediately follows an inlined text doc note.
    peeled_rem = _peel_gateway_turn_prefixes(remainder)
    if "Its content has been included below." in note_block and _CONTENT_OF_HEADER_RE.match(peeled_rem):
        return None, peeled_rem, True

    m_name = re.search(r"'([^'\r\n]{1,120})'", note_block)
    if m_name is not None:
        ref = _sanitize_grounding_ref(m_name.group(1)) or "media_note"
    elif "sent an image" in note_block:
        ref = "vision_image"
    else:
        ref = "media_attachment"

    item = {
        "source": "media_note",
        "ref": ref,
        "status": "ok",
        "turn_offset": 0,
        "excerpt": note_block,
    }
    return item, remainder, True


def _is_concise_user_caption(tail: str) -> bool:
    """Return True iff ``tail`` after ``[Content of ...]:`` matches the ``P0-1`` user-caption heuristic."""
    stripped = tail.strip()
    if not (1 <= len(stripped) <= 500):
        return False
    lines = stripped.splitlines()
    if len(lines) > 4:
        return False
    first = lines[0].lstrip()
    if first.startswith(("#", "```", "~~~", "{", "[", "- ", "* ", "+ ")) or first in {"-", "*"}:
        return False
    if any(_CAPTION_KV_EQUALS_RE.match(ln.strip()) for ln in lines if ln.strip()):
        return False
    if _CAPTION_SNAKE_CONFIG_KEY_RE.match(first):
        return False
    non_empty = [ln.strip() for ln in lines if ln.strip()]
    return not (len(non_empty) >= 2 and all(_CAPTION_YAML_KV_RE.match(ln) for ln in non_empty))


def _extract_leading_inlined_attachments(text: str) -> tuple[list[dict[str, Any]], str, bool]:
    """Extract consecutive ``[Content of <name>]:`` blocks and conservative trailing caption (``P0-1``).

    Returns ``(attachment_items, remaining_authored_text, synthesized_placeholder)``.
    """
    probe = _peel_gateway_turn_prefixes(text)
    if _CONTENT_OF_HEADER_RE.match(probe) is None:
        return [], text, False

    normalized = probe.replace("\r\n", "\n")
    lines = normalized.split("\n")
    raw_blocks: list[tuple[str, list[str]]] = []
    open_char: str | None = None
    open_len = 0
    prev_blank = True

    for ln in lines:
        if (
            open_char is None
            and prev_blank
            and ln.startswith("[Content of ")
            and ln.rstrip(" \t").endswith("]:")
        ):
            inner_name = ln[len("[Content of ") : ln.rfind("]:")].strip()
            if inner_name:
                if raw_blocks and raw_blocks[-1][1] and raw_blocks[-1][1][-1] == "":
                    raw_blocks[-1][1].pop()
                raw_blocks.append((inner_name, []))
                prev_blank = False
                continue

        if raw_blocks:
            raw_blocks[-1][1].append(ln)
        open_char, open_len = _advance_fence_state(ln, open_char, open_len)
        prev_blank = not ln.strip()

    if not raw_blocks:
        return [], text, False

    items: list[dict[str, Any]] = []
    for raw_name, body_lines in raw_blocks[:-1]:
        ref = _sanitize_grounding_ref(raw_name) or "inlined_attachment"
        body_text = "\n".join(body_lines).strip()
        if body_text:
            items.append(
                {
                    "source": "inlined_attachment",
                    "ref": ref,
                    "status": "ok",
                    "turn_offset": 0,
                    "excerpt": body_text,
                }
            )

    last_name, last_lines = raw_blocks[-1]
    last_ref = _sanitize_grounding_ref(last_name) or "inlined_attachment"
    last_chunk = "\n".join(last_lines)
    authored = ""
    synthesized = False

    if "\n\n" in last_chunk:
        doc_part, candidate_caption = last_chunk.rsplit("\n\n", 1)
        if doc_part.strip() and _is_concise_user_caption(candidate_caption):
            items.append(
                {
                    "source": "inlined_attachment",
                    "ref": last_ref,
                    "status": "ok",
                    "turn_offset": 0,
                    "excerpt": doc_part.strip(),
                }
            )
            authored = candidate_caption.strip()
        else:
            full_doc = last_chunk.strip()
            if full_doc:
                items.append(
                    {
                        "source": "inlined_attachment",
                        "ref": last_ref,
                        "status": "ok",
                        "turn_offset": 0,
                        "excerpt": full_doc,
                    }
                )
            authored = f"[Attached document: {last_ref}]"
            synthesized = True
    else:
        full_doc = last_chunk.strip()
        if full_doc:
            items.append(
                {
                    "source": "inlined_attachment",
                    "ref": last_ref,
                    "status": "ok",
                    "turn_offset": 0,
                    "excerpt": full_doc,
                }
            )
        authored = f"[Attached document: {last_ref}]"
        synthesized = True

    return items, authored, synthesized


def _extract_inline_turn_grounding_detailed(raw_text: str) -> tuple[str, list[dict[str, Any]], bool]:
    if not isinstance(raw_text, str) or not raw_text:
        return "", [], False

    had_mutating_strip = False
    working = raw_text

    # 1. Strip circular `<reflexion-memory>` blocks first (single linear pass).
    if "reflexion-memory" in working.lower():
        cleaned_rm = _INLINE_REFLEXION_MEM_SPAN_RE.sub("", working)
        if "reflexion-memory" in cleaned_rm.lower():
            cleaned_rm = _INLINE_REFLEXION_MEM_STRAY_RE.sub("", cleaned_rm)
        if cleaned_rm != working:
            working = cleaned_rm
            had_mutating_strip = True

    extracted: list[dict[str, Any]] = []
    seen_memory_bodies: set[str] = set()

    # 2. Extract and strip `<memory-context>` blocks (`memory_prefetch`, single linear pass).
    if "memory-context" in working.lower():
        def _collect_mem(match: re.Match[str]) -> str:
            body = _MEMORY_SYSTEM_NOTE_RE.sub("", match.group(1) or "").strip()
            if body and body not in seen_memory_bodies:
                seen_memory_bodies.add(body)
                extracted.append(
                    {
                        "source": "memory_prefetch",
                        "ref": "memory_prefetch",
                        "status": "ok",
                        "turn_offset": 0,
                        "excerpt": body,
                    }
                )
            return ""

        after_mem = _INLINE_MEMORY_CTX_SPAN_RE.sub(_collect_mem, working)
        if "memory-context" in after_mem.lower():
            after_mem = _INLINE_MEMORY_CTX_STRAY_RE.sub("", after_mem)
        if after_mem != working:
            working = after_mem
            had_mutating_strip = True

    # 3. Fence-aware `--- Attached Context ---` & `--- Context Warnings ---` extraction (`P1-7`).
    lines = working.splitlines()
    open_char: str | None = None
    open_len = 0
    attached_line_idx: int | None = None
    for idx, ln in enumerate(lines):
        if (
            open_char is None
            and _ATTACHED_CONTEXT_DIVIDER_RE.match(ln)
            and _looks_like_attached_context_body(lines[idx + 1 :])
        ):
            attached_line_idx = idx
            break
        open_char, open_len = _advance_fence_state(ln, open_char, open_len)

    if attached_line_idx is not None:
        attached_body = "\n".join(lines[attached_line_idx + 1 :]).strip()
        for ref, block_body in _split_attached_context_blocks(attached_body):
            extracted.append(
                {
                    "source": "attached_context",
                    "ref": ref,
                    "status": "ok",
                    "turn_offset": 0,
                    "excerpt": block_body,
                }
            )
        lines = lines[:attached_line_idx]
        had_mutating_strip = True

    open_char = None
    open_len = 0
    warnings_line_idx: int | None = None
    for idx, ln in enumerate(lines):
        if (
            open_char is None
            and _CONTEXT_WARNINGS_DIVIDER_RE.match(ln)
            and _looks_like_context_warnings_body(lines[idx + 1 :])
        ):
            warnings_line_idx = idx
            break
        open_char, open_len = _advance_fence_state(ln, open_char, open_len)

    if warnings_line_idx is not None:
        warnings_body = "\n".join(lines[warnings_line_idx + 1 :]).strip()
        if warnings_body:
            extracted.append(
                {
                    "source": "context_warning",
                    "ref": "context_warnings",
                    "status": "warning",
                    "turn_offset": 0,
                    "excerpt": warnings_body,
                }
            )
        lines = lines[:warnings_line_idx]
        had_mutating_strip = True

    if attached_line_idx is not None or warnings_line_idx is not None:
        working = "\n".join(lines).rstrip()

    # 3.5. Strip leading gateway `<channel_context>` / `[New message]` / `[Discord attachment notice]`
    #      scaffolding so other participants' messages never poison authored `json_only` detection.
    working, stripped_scaffolding = _peel_gateway_envelope_scaffolding(working)
    if stripped_scaffolding:
        had_mutating_strip = True

    # 4. Leading `[Replying to...: "..."]` (`quoted_reply`), `[The user sent ...]` (`media_note`),
    #    and `[Content of <name>]:` (`inlined_attachment`, `P0-1`).
    synthesized_placeholder = False
    for _ in range(8):
        quote_excerpt, after_quote = _extract_leading_quoted_reply(working)
        if quote_excerpt is not None:
            had_mutating_strip = True
            working = after_quote
            if quote_excerpt:
                extracted.append(
                    {
                        "source": "quoted_reply",
                        "ref": "reply_to",
                        "status": "ok",
                        "turn_offset": 0,
                        "excerpt": quote_excerpt,
                    }
                )
            continue

        media_item, after_media, consumed_media = _extract_leading_media_note(working)
        if consumed_media:
            had_mutating_strip = True
            working = after_media
            if media_item is not None:
                extracted.append(media_item)
            continue
        break

    inlined_items, after_inlined, used_placeholder = _extract_leading_inlined_attachments(working)
    if inlined_items:
        had_mutating_strip = True
        extracted.extend(inlined_items)
        working = after_inlined
        synthesized_placeholder = used_placeholder

    if not extracted and not had_mutating_strip:
        return raw_text, [], False

    ordered = sorted(
        extracted,
        key=lambda item: _GROUNDING_SOURCE_PRIORITY.get(str(item.get("source") or ""), 99),
    )
    redacted_ordered: list[dict[str, Any]] = []
    for item in ordered:
        if len(redacted_ordered) >= MAX_TURN_GROUNDING_ITEMS:
            break
        src = str(item.get("source") or "")
        clean_ref = _sanitize_grounding_ref(item.get("ref") or src) or src
        clean_exc = _redact_and_bound_excerpt(
            str(item.get("excerpt") or ""), MAX_EVIDENCE_EXCERPT_CHARS
        )
        if clean_exc.strip():
            redacted_ordered.append(
                {
                    "source": src,
                    "ref": clean_ref,
                    "status": str(item.get("status") or "ok"),
                    "turn_offset": int(item.get("turn_offset", 0)),
                    "excerpt": clean_exc,
                }
            )
    return working.strip(), redacted_ordered, synthesized_placeholder


def extract_inline_turn_grounding(raw_text: str) -> tuple[str, list[dict[str, Any]]]:
    """Extract inline turn-start grounding blocks and return ``(authored_user_text, grounding_items)``."""
    authored, items, _ = _extract_inline_turn_grounding_detailed(raw_text)
    return authored, items


def normalize_user_message_with_grounding(
    user_message: Any,
) -> tuple[str, PromptConstraints, list[dict[str, Any]]]:
    """Normalize ``user_message``, extract inline grounding, and run ``json_only`` on authored text only."""
    attachment_count = 0
    blocks: list[str] = []

    if user_message is None:
        blocks = []
    elif isinstance(user_message, str):
        blocks = [user_message] if user_message else []
    elif isinstance(user_message, (list, tuple)):
        blocks, attachment_count = _extract_content_parts(user_message)
    elif isinstance(user_message, Mapping):
        if "content" in user_message and "type" not in user_message:
            inner = user_message.get("content")
            if isinstance(inner, str):
                blocks = [inner] if inner else []
            elif isinstance(inner, (list, tuple)):
                blocks, attachment_count = _extract_content_parts(inner)
        else:
            blocks, attachment_count = _extract_content_parts([user_message])
    else:
        try:
            coerced = str(user_message)
            blocks = [coerced] if coerced else []
        except Exception:
            blocks = []

    if not blocks:
        constraints = PromptConstraints(
            json_only=False,
            attachment_count=attachment_count,
            has_constraints=False,
        )
        return "", constraints, []

    authored_parts: list[str] = []
    json_probe_parts: list[str] = []
    all_grounding: list[dict[str, Any]] = []
    any_extracted = False

    for blk in blocks:
        authored_blk, blk_items, is_placeholder = _extract_inline_turn_grounding_detailed(blk)
        if blk_items or authored_blk != blk:
            any_extracted = True
        if authored_blk:
            authored_parts.append(authored_blk)
            if not is_placeholder:
                json_probe_parts.append(authored_blk)
        all_grounding.extend(blk_items)

    if not any_extracted:
        raw_joined = "\n".join(blocks)
        redacted = local_redact(raw_joined, force=True)
        json_only = _detect_json_only(redacted)
        return (
            redacted,
            PromptConstraints(
                json_only=json_only,
                attachment_count=attachment_count,
                has_constraints=bool(json_only),
            ),
            [],
        )

    ordered_grounding = sorted(
        all_grounding,
        key=lambda item: _GROUNDING_SOURCE_PRIORITY.get(str(item.get("source") or ""), 99),
    )
    authored_joined = "\n".join(authored_parts)
    authored_redacted = local_redact(authored_joined, force=True)
    json_probe_redacted = local_redact("\n".join(json_probe_parts), force=True)
    json_only = _detect_json_only(json_probe_redacted)

    if authored_redacted.strip():
        user_text = authored_redacted
    else:
        raw_fallback = _INLINE_REFLEXION_MEM_SPAN_RE.sub("", "\n".join(blocks))
        raw_fallback = _INLINE_REFLEXION_MEM_STRAY_RE.sub("", raw_fallback)
        user_text = local_redact(raw_fallback.strip(), force=True)

    constraints = PromptConstraints(
        json_only=json_only,
        attachment_count=attachment_count,
        has_constraints=bool(json_only),
    )
    return user_text, constraints, ordered_grounding


def normalize_user_message(user_message: Any) -> tuple[str, PromptConstraints]:
    """Normalize string or multimodal OpenAI/Hermes `user_message` and redact secrets.

    Never reads or stringifies binary/base64 attachment payloads.
    """
    user_text, constraints, _ = normalize_user_message_with_grounding(user_message)
    return user_text, constraints


@dataclass
class GroundingItem:
    """Normalized, secret-redacted turn-start or bounded prior-turn grounding record."""

    index: int
    source: str
    ref: str
    status: str
    turn_offset: int
    redacted_excerpt: str

    def __post_init__(self) -> None:
        self.index = max(1, int(self.index))
        self.source = _sanitize_header_token(self.source).lower() or "unknown"
        self.ref = _sanitize_grounding_ref(self.ref) or self.source
        self.status = _sanitize_header_token(self.status).lower() or "ok"
        self.turn_offset = int(self.turn_offset)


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


def _adjust_head_cut_for_sentinels(text: str, cut: int) -> int:
    if cut <= 0 or cut >= len(text):
        return max(0, min(len(text), cut))
    win_start = max(0, cut - 512)
    win_end = min(len(text), cut + 512)
    for match in _PROTECTED_SENTINEL_RE.finditer(text, win_start, win_end):
        if match.start() < cut < match.end():
            cut = match.start()
            break
    guil_start = max(0, cut - 256)
    last_open = text.rfind("«", guil_start, cut)
    if (
        last_open != -1
        and text.find("»", last_open, cut) == -1
        and text.find("\n", last_open, cut) == -1
        and text[last_open + 1 : last_open + 7].lower() == "redact"
    ):
        cut = last_open
    br_start = max(0, cut - 256)
    last_br = text.rfind("[", br_start, cut)
    if (
        last_br != -1
        and text.find("]", last_br, cut) == -1
        and text.find("\n", last_br, cut) == -1
        and text[last_br + 1 : last_br + 7].lower() == "redact"
    ):
        cut = last_br
    return cut


def _adjust_tail_cut_for_sentinels(text: str, tail_start: int) -> int:
    if tail_start <= 0 or tail_start >= len(text):
        return max(0, min(len(text), tail_start))
    win_start = max(0, tail_start - 512)
    win_end = min(len(text), tail_start + 512)
    for match in _PROTECTED_SENTINEL_RE.finditer(text, win_start, win_end):
        if match.start() < tail_start < match.end():
            tail_start = match.end()
            break
    guil_end = min(len(text), tail_start + 256)
    first_close = text.find("»", tail_start, guil_end)
    if first_close != -1 and text.find("«", tail_start, first_close) == -1:
        guil_open_before = text.rfind("«", max(0, tail_start - 256), tail_start)
        if (
            guil_open_before != -1
            and text.find("\n", guil_open_before, first_close) == -1
            and text[guil_open_before + 1 : guil_open_before + 7].lower() == "redact"
        ):
            tail_start = first_close + 1
    br_end = min(len(text), tail_start + 256)
    first_br_close = text.find("]", tail_start, br_end)
    if first_br_close != -1 and text.find("[", tail_start, first_br_close) == -1:
        br_open_before = text.rfind("[", max(0, tail_start - 256), tail_start)
        if (
            br_open_before != -1
            and text.find("\n", br_open_before, first_br_close) == -1
            and text[br_open_before + 1 : br_open_before + 7].lower() == "redact"
        ):
            tail_start = first_br_close + 1
    return tail_start


def elide_head_tail(text: str, max_chars: int, *, head_ratio: float = 0.5) -> str:
    """Elide middle of `text` within `max_chars` without splitting `«...»` or `[REDACTED...]` sentinels."""
    if max_chars <= 0 or not text:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= len(_ELISION_MARKER) + 4:
        return text[: _adjust_head_cut_for_sentinels(text, max_chars)]

    clamped_ratio = min(0.9, max(0.1, float(head_ratio)))
    budget = max_chars - len(_ELISION_MARKER)
    head_end = _adjust_head_cut_for_sentinels(text, int(budget * clamped_ratio))
    tail_len = budget - int(budget * clamped_ratio)
    tail_start = _adjust_tail_cut_for_sentinels(text, len(text) - tail_len)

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


_MAX_SHELL_PARSE_DEPTH: Final[int] = 24


def _strip_outer_subshell(cmd: str) -> str:
    """Strip balanced outer `( ... )` subshell grouping in O(N) time while respecting quotes."""
    cur = cmd.strip()
    n = len(cur)
    if n < 2 or cur[0] != "(" or cur[-1] != ")":
        return cur
    open_stack: list[int] = []
    match_close: dict[int, int] = {}
    quote: str | None = None
    escaped = False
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
            open_stack.append(idx)
        elif ch == ")" and open_stack:
            match_close[open_stack.pop()] = idx

    lo, hi = 0, n - 1
    while lo < hi:
        while lo <= hi and cur[lo].isspace():
            lo += 1
        while hi >= lo and cur[hi].isspace():
            hi -= 1
        if lo < hi and cur[lo] == "(" and match_close.get(lo) == hi:
            lo += 1
            hi -= 1
        else:
            break
    return cur[lo : hi + 1].strip()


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


def _extract_test_runner_info(
    command: str,
    *,
    _depth: int = 0,
) -> tuple[str, tuple[str, ...]] | None:
    if not command or _depth >= _MAX_SHELL_PARSE_DEPTH:
        return None
    cleaned = _strip_command_prefixes(command)
    candidates = [cleaned, *(seg for _, seg in _split_shell_control_ops(cleaned))]
    for seg in candidates:
        info = _classify_single_test_segment(seg)
        if info is not None:
            return info
        unwrapped = _strip_outer_subshell(seg.strip())
        if unwrapped != seg.strip():
            nested = _extract_test_runner_info(unwrapped, _depth=_depth + 1)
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


def _classify_exit1_expr(expr: str, *, _depth: int = 0) -> tuple[bool, bool]:
    """Return `(can_exit1_unbenign, can_exit1_benign)` across `;`, `&&`, and `||` control flow."""
    if _depth >= _MAX_SHELL_PARSE_DEPTH:
        return (True, False)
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
            return _classify_exit1_expr(unwrapped, _depth=_depth + 1)
        if _is_pure_setup_segment(only_seg):
            return (False, False)
        cleaned_seg = _strip_command_prefixes(only_seg)
        if not cleaned_seg:
            return (False, False)
        if cleaned_seg != only_seg and any(tok in cleaned_seg for tok in ("&&", "||", ";", "\n")):
            return _classify_exit1_expr(cleaned_seg, _depth=_depth + 1)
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
            seg_state = _classify_exit1_expr(seg, _depth=_depth + 1)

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

    exe = tokens[0].rsplit("/", 1)[-1][:64].lower()
    m_ver = _INTERP_WITH_VERSION_RE.match(exe)
    base_interp = m_ver.group(1) if m_ver is not None else exe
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


def _waterfill_excerpt_caps(entries: list[tuple[int, int]], budget: int) -> dict[int, int]:
    if budget <= 0 or not entries:
        return {}
    total = sum(length for _, length in entries)
    if total <= budget:
        return dict(entries)
    caps: dict[int, int] = {}
    rem_budget = budget
    rem_count = len(entries)
    for idx, length in sorted(entries, key=lambda pair: pair[1]):
        share = rem_budget // rem_count if rem_count > 0 else 0
        actual = min(length, share)
        caps[idx] = actual
        rem_budget -= actual
        rem_count -= 1
    return caps


class EvidenceLedger:
    """Bounded per-turn in-memory store of redacted tool execution and turn-start grounding evidence."""

    def __init__(self) -> None:
        self._items: list[EvidenceItem] = []
        self._total_calls: int = 0
        self._grounding_items: list[GroundingItem] = []
        self._authoritative_grounding_seeded: bool = False

    @property
    def items(self) -> list[EvidenceItem]:
        return list(self._items)

    @property
    def grounding_items(self) -> list[GroundingItem]:
        return list(self._grounding_items)

    @property
    def tool_call_count(self) -> int:
        return self._total_calls

    @property
    def primary_grounding_count(self) -> int:
        return sum(
            1
            for g in self._grounding_items
            if g.turn_offset == 0 and g.source in PRIMARY_TURN_GROUNDING_SOURCES
        )

    @property
    def quote_or_media_grounding_count(self) -> int:
        return sum(
            1
            for g in self._grounding_items
            if g.turn_offset == 0 and g.source in {"quoted_reply", "media_note"}
        )

    @property
    def explicit_grounding_count(self) -> int:
        return self.primary_grounding_count + self.quote_or_media_grounding_count

    @property
    def memory_grounding_count(self) -> int:
        return sum(
            1 for g in self._grounding_items if g.turn_offset == 0 and g.source == "memory_prefetch"
        )

    @property
    def prior_tool_count(self) -> int:
        return sum(
            1 for g in self._grounding_items if g.turn_offset < 0 and g.source == "prior_tool"
        )

    @property
    def evidence_item_count(self) -> int:
        return self._total_calls + len(self._grounding_items)

    def seed_turn_grounding(
        self,
        raw_items: Any,
        *,
        authoritative: bool = False,
        max_prior_turns: int = DEFAULT_PRIOR_TOOL_GROUNDING_TURNS,
    ) -> None:
        """Seed redacted turn-start / historical grounding items (enforcing ``P1-5`` non-clobbering)."""
        if raw_items is None or not isinstance(raw_items, (list, tuple)):
            return
        if authoritative:
            if self._authoritative_grounding_seeded:
                return
        elif self._authoritative_grounding_seeded or self._grounding_items:
            return

        try:
            clamped_prior = max(
                MIN_PRIOR_TOOL_GROUNDING_TURNS,
                min(MAX_PRIOR_TOOL_GROUNDING_TURNS, int(max_prior_turns)),
            )
        except (TypeError, ValueError, OverflowError):
            clamped_prior = DEFAULT_PRIOR_TOOL_GROUNDING_TURNS

        raw_candidates: list[tuple[tuple[int, int, int], str, str, str, int, str]] = []
        for seq_idx, entry in enumerate(raw_items):
            if isinstance(entry, GroundingItem):
                raw_source = entry.source
                raw_ref = entry.ref
                raw_status = entry.status
                raw_offset: Any = entry.turn_offset
                raw_excerpt: Any = entry.redacted_excerpt
            elif isinstance(entry, Mapping):
                raw_source = str(entry.get("source") or "")
                raw_ref = str(entry.get("ref") or "")
                raw_status = str(entry.get("status") or "ok")
                raw_offset = entry.get("turn_offset", 0)
                raw_excerpt = (
                    entry.get("redacted_excerpt")
                    if "redacted_excerpt" in entry
                    else entry.get("excerpt", "")
                )
            else:
                continue

            clean_source = _sanitize_header_token(raw_source).lower()
            if clean_source not in TURN_GROUNDING_SOURCES:
                continue

            coerced_offset = _coerce_int(raw_offset)
            turn_offset = 0 if coerced_offset is None else coerced_offset
            if clean_source == "prior_tool":
                if turn_offset >= 0 or abs(turn_offset) > clamped_prior:
                    continue
            else:
                turn_offset = 0

            raw_excerpt_str = str(raw_excerpt or "")
            if not raw_excerpt_str.strip():
                continue

            prio = (
                0 if turn_offset == 0 else 1,
                _GROUNDING_SOURCE_PRIORITY.get(clean_source, 99)
                if turn_offset == 0
                else abs(turn_offset),
                seq_idx,
            )
            raw_candidates.append(
                (
                    prio,
                    clean_source,
                    str(raw_ref or ""),
                    str(raw_status or "ok"),
                    turn_offset,
                    raw_excerpt_str,
                )
            )

        raw_candidates.sort(key=lambda row: row[0])
        parsed: list[GroundingItem] = []
        for _, src, r_ref, r_st, off, r_exc in raw_candidates:
            if len(parsed) >= MAX_TURN_GROUNDING_ITEMS:
                break
            excerpt = _redact_and_bound_excerpt(r_exc, MAX_EVIDENCE_EXCERPT_CHARS)
            if not excerpt.strip():
                continue
            clean_ref = _sanitize_grounding_ref(r_ref or src) or src
            clean_status = _sanitize_header_token(r_st).lower() or "ok"
            parsed.append(
                GroundingItem(
                    index=len(parsed) + 1,
                    source=src,
                    ref=clean_ref,
                    status=clean_status,
                    turn_offset=off,
                    redacted_excerpt=excerpt,
                )
            )

        if authoritative:
            if not parsed and self._grounding_items:
                return
            self._grounding_items = parsed
            self._authoritative_grounding_seeded = True
        elif parsed:
            self._grounding_items = parsed

    def tool_names(self) -> tuple[str, ...]:
        seen: dict[str, None] = {}
        for item in self._items:
            if item.tool_name and item.tool_name not in seen:
                seen[item.tool_name] = None
        for g in self._grounding_items:
            if g.source in TURN_GROUNDING_SOURCES and g.source not in seen:
                seen[g.source] = None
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
        if not self._items and not self._grounding_items:
            return "<evidence_ledger tool_calls=0 />"[:cap]

        # P2-13: when >= 4 live tool calls exist in the current turn, drop stale turn_offset <= -2 items.
        if len(self._items) >= 4:
            kept_grounding = [
                g
                for g in self._grounding_items
                if not (g.source == "prior_tool" and g.turn_offset <= -2)
            ]
        else:
            kept_grounding = list(self._grounding_items)

        unresolved_count = len(self.unresolved_errors())
        if kept_grounding:
            open_tag = (
                f"<evidence_ledger tool_calls={self._total_calls} "
                f"retained={len(self._items)} turn_grounding={len(kept_grounding)} "
                f"unresolved_errors={unresolved_count}>"
            )
        else:
            open_tag = (
                f"<evidence_ledger tool_calls={self._total_calls} "
                f"retained={len(self._items)} unresolved_errors={unresolved_count}>"
            )
        close_tag = "</evidence_ledger>"

        # Unified entry table: `(is_prior_tool, header, redacted_excerpt)`
        entries: list[tuple[bool, str, str]] = []
        for g_pos, g in enumerate(kept_grounding, start=1):
            safe_src = _sanitize_header_token(g.source).lower() or "unknown"
            safe_ref = _sanitize_grounding_ref(g.ref) or safe_src
            safe_status = _sanitize_header_token(g.status).lower() or "ok"
            is_prior = safe_src == "prior_tool" or g.turn_offset < 0
            g_attrs = [
                f"G#{g_pos}",
                f"source={safe_src}",
                f"ref={safe_ref}",
                f"status={safe_status}",
            ]
            if is_prior:
                g_attrs.append(f"turn_offset={g.turn_offset}")
                g_attrs.append("note=HISTORICAL_PRIOR_TURN_CONTEXT")
            entries.append((is_prior, f"[{' '.join(g_attrs)}]", g.redacted_excerpt))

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
            entries.append((False, " ".join(parts), item.redacted_excerpt))

        non_empty = [(i, len(exc)) for i, (_, _, exc) in enumerate(entries) if exc]
        indent_overhead = sum(
            min(128, (entries[i][2].count("\n") + 1) * 2 + 2) for i, _ in non_empty
        )
        fixed_overhead = (
            len(open_tag)
            + len(close_tag)
            + 2
            + sum(len(hdr) + 1 for _, hdr, _ in entries)
            + indent_overhead
        )
        avail_excerpt = max(0, cap - fixed_overhead)

        prior_non_empty = [(i, ln) for i, ln in non_empty if entries[i][0]]
        primary_non_empty = [(i, ln) for i, ln in non_empty if not entries[i][0]]

        if self._total_calls > 0 and prior_non_empty:
            # P2-13: cap historical prior_tool items to <= 25% of avail_excerpt when live tool calls exist.
            prior_caps = _waterfill_excerpt_caps(prior_non_empty, avail_excerpt // 4)
            rem_primary_budget = max(0, avail_excerpt - sum(prior_caps.values()))
            primary_caps = _waterfill_excerpt_caps(primary_non_empty, rem_primary_budget)
            item_caps = {**prior_caps, **primary_caps}
        else:
            item_caps = _waterfill_excerpt_caps(non_empty, avail_excerpt)

        lines: list[str] = [open_tag]
        for idx, (_, hdr, exc) in enumerate(entries):
            lines.append(hdr)
            budget_i = item_caps.get(idx, 0)
            if exc and budget_i > 0:
                clipped = escape_prompt_xml_tags(elide_head_tail(exc, budget_i))
                if clipped:
                    lines.append("\n".join(f"  {ln}" for ln in clipped.splitlines()))
        lines.append(close_tag)

        rendered = "\n".join(lines)
        if len(rendered) <= cap:
            return rendered

        # Tight-cap fallback when headers alone approach `cap`, protecting `«...»` & `[REDACTED...]`.
        suffix = f"\n{close_tag}"
        if cap <= len(suffix) + 4:
            return rendered[: _adjust_head_cut_for_sentinels(rendered, cap)]
        cut = _adjust_head_cut_for_sentinels(rendered, cap - len(suffix))
        return f"{rendered[:cut]}{suffix}"

    def clear_excerpts(self) -> None:
        """Zero out `redacted_excerpt` strings after foreground turn settlement."""
        for item in self._items:
            item.redacted_excerpt = ""
        for g in self._grounding_items:
            g.redacted_excerpt = ""

    def snapshot(self) -> EvidenceLedger:
        """Deep immutable-safe copy for `async_audit` / `async_edit` background worker handoff."""
        clone = EvidenceLedger()
        clone._total_calls = self._total_calls
        clone._items = [replace(item) for item in self._items]
        clone._grounding_items = [replace(g) for g in self._grounding_items]
        clone._authoritative_grounding_seeded = self._authoritative_grounding_seeded
        return clone

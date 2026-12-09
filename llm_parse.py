"""Kwarg-compatible invocation and ``<think>``-aware structured JSON recovery for ``hermes-reflexion``.

Provides pure-stdlib helpers shared by ``__init__.py`` and ``runtime.py``:
  - ``call_with_supported_kwargs``: two-stage ``inspect.signature`` + ``TypeError``/``RuntimeError``
    optional keyword negotiation across in-process ``PluginContext`` and ``RemotePluginContext``.
  - ``_strip_think_outside_json_strings``: RFC 8259 string-aware ``<think>``/``<thinking>`` stripper
    that ignores unbalanced leading prose quotes while preserving literal ``<think`` substrings
    inside genuine JSON object string values.
  - ``_normalize_structured_payload`` & ``_recover_or_classify_structured_output``: structured JSON
    recovery and closed zero-PII ``ERR_LLM_*`` error classification.
"""

from __future__ import annotations

import inspect
import json
import math
import re
from collections.abc import Callable, Mapping
from typing import Any, Final

try:
    from . import constants as _c
except ImportError:
    import constants as _c  # type: ignore[no-redef]

__all__ = [
    "_extract_llm_total_tokens",
    "_normalize_structured_payload",
    "_recover_or_classify_structured_output",
    "_strip_think_outside_json_strings",
    "call_with_supported_kwargs",
]

MAX_JSON_SCAN_OFFSETS: Final[int] = 32

_UNEXPECTED_KWARG_RE: Final[re.Pattern[str]] = re.compile(
    r"unexpected keyword argument\s+['\"`]([A-Za-z_][A-Za-z0-9_]*)['\"`]"
)
_JSON_FENCE_RE: Final[re.Pattern[str]] = re.compile(
    r"```(?:json)?\s*(.*?)```",
    re.DOTALL | re.IGNORECASE,
)
_THINK_OPEN_AT_POS_RE: Final[re.Pattern[str]] = re.compile(
    r"<(think(?:ing)?)(?=$|[\s>/])[^>]*>?",
    re.IGNORECASE,
)
_THINK_CLOSE_TAG_RE_BY_NAME: Final[dict[str, re.Pattern[str]]] = {
    "think": re.compile(r"</think\s*>", re.IGNORECASE),
    "thinking": re.compile(r"</thinking\s*>", re.IGNORECASE),
}
_THINK_ANY_CLOSE_TAG_RE: Final[re.Pattern[str]] = re.compile(r"</think(?:ing)?\s*>", re.IGNORECASE)
_JSON_STRING_PREDECESSORS: Final[frozenset[str]] = frozenset({"{", "[", ",", ":"})
_JSON_STRING_SUCCESSORS: Final[frozenset[str]] = frozenset({":", ",", "}", "]"})


def call_with_supported_kwargs(
    target_fn: Callable[..., Any],
    invoke_fn: Callable[..., Any],
    *,
    optional_kwargs: Mapping[str, Any] | None = None,
) -> tuple[Any, frozenset[str]]:
    """Invoke ``invoke_fn(**accepted_optional_kwargs)`` across Hermes ``PluginContext`` versions.

    Negotiates optional newer keyword arguments in two stages:
      1. ``inspect.signature(target_fn)`` pre-filtering when ``target_fn`` exposes an explicit
         parameter list without ``**kwargs`` (zero exception overhead on in-process ``PluginContext``).
      2. Iterative ``(TypeError, RuntimeError)`` retry stripping rejected optional keyword arguments
         when ``target_fn`` is a ``(*args, **kwargs)`` proxy (such as ``RemotePluginContext``'s
         ``functools.partial`` bridge raising ``TypeError`` or ``PluginHostError``) or an opaque
         callable. Unrelated ``TypeError``/``RuntimeError`` exceptions inside the callee propagate.
    """
    opt = dict(optional_kwargs) if optional_kwargs else {}
    if not opt:
        return invoke_fn(), frozenset()

    try:
        params = inspect.signature(target_fn).parameters
    except (TypeError, ValueError):
        active_opt = dict(opt)
    else:
        if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            active_opt = dict(opt)
        else:
            accepted_names = {
                name
                for name, param in params.items()
                if param.kind
                in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
            }
            active_opt = {k: v for k, v in opt.items() if k in accepted_names}

    max_retries = len(active_opt)
    for _ in range(max_retries + 1):
        try:
            return invoke_fn(**active_opt), frozenset(active_opt)
        except (TypeError, RuntimeError) as exc:
            if not active_opt:
                raise
            msg = str(exc)
            if "unexpected keyword argument" not in msg:
                raise
            match = _UNEXPECTED_KWARG_RE.search(msg)
            if match is not None:
                bad_key = match.group(1)
                if bad_key not in active_opt:
                    raise
                active_opt.pop(bad_key, None)
                continue
            mentioned = [k for k in active_opt if k in msg]
            if mentioned:
                for k in mentioned:
                    active_opt.pop(k, None)
            else:
                active_opt.pop(next(reversed(active_opt)), None)

    return invoke_fn(), frozenset()


def _nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _extract_llm_total_tokens(result: Any) -> int:
    usage = result.get("usage") if isinstance(result, Mapping) else getattr(result, "usage", None)
    if isinstance(usage, Mapping):
        total = _nonneg_int(usage.get("total_tokens"))
        if total > 0:
            return total
        return _nonneg_int(usage.get("input_tokens")) + _nonneg_int(usage.get("output_tokens"))
    if usage is not None:
        total = _nonneg_int(getattr(usage, "total_tokens", 0))
        if total > 0:
            return total
        return _nonneg_int(getattr(usage, "input_tokens", 0)) + _nonneg_int(
            getattr(usage, "output_tokens", 0)
        )
    if isinstance(result, Mapping):
        return _nonneg_int(result.get("total_tokens"))
    return _nonneg_int(getattr(result, "total_tokens", 0))


def _normalize_structured_payload(payload: Any, schema_name: str) -> dict[str, Any] | None:
    """Validate and normalize a candidate structured dict against ``schema_name`` semantics."""
    if not isinstance(payload, Mapping):
        return None
    d = dict(payload)

    if schema_name == "reflexion.verifier":
        if "flagged" not in d:
            return None
        raw_flagged = d.get("flagged")
        if isinstance(raw_flagged, bool):
            flagged = raw_flagged
        elif isinstance(raw_flagged, str):
            tok = raw_flagged.strip().lower()
            if tok == "true":
                flagged = True
            elif tok == "false":
                flagged = False
            else:
                return None
        else:
            return None

        raw_issues = d.get("issues")
        if raw_issues is None:
            issues_list: list[dict[str, Any]] = []
        elif isinstance(raw_issues, list):
            issues_list = []
            for item in raw_issues:
                if not isinstance(item, Mapping):
                    return None
                if item.get("code") is not None and not isinstance(item.get("code"), str):
                    return None
                if item.get("evidence_ref") is not None and not isinstance(item.get("evidence_ref"), str):
                    return None
                if item.get("fix_directive") is not None and not isinstance(item.get("fix_directive"), str):
                    return None
                raw_conf = item.get("confidence")
                if raw_conf is not None:
                    if isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float, str)):
                        return None
                    try:
                        conf_val = float(raw_conf)
                    except (TypeError, ValueError):
                        return None
                    if not math.isfinite(conf_val):
                        return None
                issues_list.append(dict(item))
        else:
            return None

        d["flagged"] = flagged
        d["issues"] = issues_list
        return d

    if schema_name == "reflexion.reflect_patch":
        raw_patch = d.get("patched_response")
        if not isinstance(raw_patch, str):
            return None
        raw_lesson = d.get("reflection_lesson")
        if raw_lesson is None:
            d["reflection_lesson"] = ""
        elif isinstance(raw_lesson, str):
            d["reflection_lesson"] = raw_lesson
        else:
            return None

        raw_corr = d.get("corrections")
        if raw_corr is None:
            d["corrections"] = []
        elif isinstance(raw_corr, str):
            d["corrections"] = [raw_corr] if raw_corr.strip() else []
        elif isinstance(raw_corr, list):
            d["corrections"] = [x for x in raw_corr if isinstance(x, str)]
        else:
            return None
        return d

    if schema_name == "reflexion.reflect_only":
        raw_lesson = d.get("reflection_lesson")
        if not isinstance(raw_lesson, str) or not raw_lesson.strip():
            return None
        return d

    return d


def _find_json_string_end(text: str, quote_idx: int) -> int | None:
    """Return closing quote index iff ``text[quote_idx:]`` opens a valid RFC 8259 JSON string token."""
    n = len(text)
    j = quote_idx + 1
    while j < n:
        ch = text[j]
        if ch == "\\":
            if j + 1 >= n or text[j + 1] in ("\n", "\r"):
                return None
            j += 2
            continue
        if ch in ("\n", "\r"):
            return None
        if ch == '"':
            k = j + 1
            while k < n and text[k] in (" ", "\t", "\n", "\r"):
                k += 1
            if k == n or text[k] in _JSON_STRING_SUCCESSORS:
                return j
            return None
        j += 1
    return None


def _strip_think_outside_json_strings(raw_text: str) -> tuple[str, bool]:
    """Strip closed ``<think>...</think>`` blocks outside JSON strings and stop at unclosed ``<think``.

    Preserves literal ``<think`` / ``</think>`` substrings inside RFC 8259 double-quoted JSON
    string values of ``{...}`` objects while preventing unbalanced quotes in leading prose
    (e.g. ``[see "note] <think>...</think>``) from suppressing ``<think>`` stripping.
    """
    out: list[str] = []
    n = len(raw_text)
    i = 0
    brace_depth = 0
    prev_sig = ""
    has_unclosed_think = False

    while i < n:
        ch = raw_text[i]

        if ch == '"' and brace_depth > 0 and prev_sig in _JSON_STRING_PREDECESSORS:
            end_quote = _find_json_string_end(raw_text, i)
            if end_quote is not None:
                out.append(raw_text[i : end_quote + 1])
                prev_sig = '"'
                i = end_quote + 1
                continue

        if ch == "<":
            open_match = _THINK_OPEN_AT_POS_RE.match(raw_text, i)
            if open_match is not None:
                open_tok = open_match.group(0)
                if open_tok.endswith("/>"):
                    brace_depth = 0
                    prev_sig = ""
                    i = open_match.end()
                    continue
                if not open_tok.endswith(">"):
                    has_unclosed_think = True
                    break
                tag_key = open_match.group(1).lower()
                close_match = _THINK_CLOSE_TAG_RE_BY_NAME[tag_key].search(
                    raw_text, open_match.end()
                ) or _THINK_ANY_CLOSE_TAG_RE.search(raw_text, open_match.end())
                if close_match is None:
                    has_unclosed_think = True
                    break
                if out and not out[-1].isspace():
                    out.append("\n")
                brace_depth = 0
                prev_sig = ""
                i = close_match.end()
                continue

            close_only = _THINK_ANY_CLOSE_TAG_RE.match(raw_text, i)
            if close_only is not None:
                tail = raw_text[close_only.end() :]
                if "{" in tail or "[" in tail:
                    out.clear()
                    brace_depth = 0
                    prev_sig = ""
                i = close_only.end()
                continue

        if ch == "{":
            brace_depth += 1
            prev_sig = "{"
        elif ch == "}":
            if brace_depth > 0:
                brace_depth -= 1
            prev_sig = "}" if brace_depth > 0 else ""
        elif brace_depth > 0 and not ch.isspace():
            prev_sig = ch

        out.append(ch)
        i += 1

    return "".join(out), has_unclosed_think


def _recover_or_classify_structured_output(
    raw_result: Any,
    *,
    schema_name: str,
) -> tuple[dict[str, Any] | None, str, str | None]:
    """Recover ``<think>``-wrapped or fenced JSON for ``schema_name``, or return a closed error code."""
    if raw_result is None:
        return None, "", _c.ERR_LLM_EMPTY_OUTPUT

    if isinstance(raw_result, Mapping):
        if "parsed" not in raw_result and "text" not in raw_result:
            norm = _normalize_structured_payload(raw_result, schema_name)
            if norm is not None:
                return norm, "", None
            return None, "", _c.ERR_LLM_SCHEMA_INVALID
        raw_text = str(raw_result.get("text") or "")
        pre_parsed = raw_result.get("parsed")
    else:
        raw_text = str(getattr(raw_result, "text", "") or "")
        pre_parsed = getattr(raw_result, "parsed", None)

    if not raw_text.strip():
        if pre_parsed is not None:
            norm = _normalize_structured_payload(pre_parsed, schema_name)
            if norm is not None:
                return norm, raw_text, None
            err = (
                _c.ERR_LLM_SCHEMA_INVALID
                if isinstance(pre_parsed, Mapping)
                else _c.ERR_LLM_NON_OBJECT_JSON
            )
            return None, raw_text, err
        return None, raw_text, _c.ERR_LLM_EMPTY_OUTPUT

    scan_target, has_unclosed_think = _strip_think_outside_json_strings(raw_text)
    had_outer_think = has_unclosed_think or (scan_target != raw_text)
    saw_valid_json = False
    saw_json_object = False

    if pre_parsed is not None and not had_outer_think:
        saw_valid_json = True
        if isinstance(pre_parsed, Mapping):
            saw_json_object = True
        norm = _normalize_structured_payload(pre_parsed, schema_name)
        if norm is not None:
            return norm, raw_text, None

    scan_stripped = scan_target.strip()
    if not scan_stripped:
        return (
            None,
            raw_text,
            _c.ERR_LLM_THINK_TRUNCATED if has_unclosed_think else _c.ERR_LLM_EMPTY_OUTPUT,
        )

    # (a) Direct JSON parse of cleaned reply
    try:
        loaded = json.loads(scan_stripped)
    except ValueError:
        pass
    else:
        saw_valid_json = True
        if isinstance(loaded, Mapping):
            saw_json_object = True
        norm = _normalize_structured_payload(loaded, schema_name)
        if norm is not None:
            return norm, raw_text, None
        if not has_unclosed_think:
            return (
                None,
                raw_text,
                _c.ERR_LLM_SCHEMA_INVALID if saw_json_object else _c.ERR_LLM_NON_OBJECT_JSON,
            )

    # (b) Fenced ```json ... ``` blocks in reverse order (preferring final conclusion block)
    for block in reversed(_JSON_FENCE_RE.findall(scan_target)):
        candidate = block.strip()
        if not candidate:
            continue
        try:
            loaded = json.loads(candidate)
        except ValueError:
            continue
        saw_valid_json = True
        if isinstance(loaded, Mapping):
            saw_json_object = True
        norm = _normalize_structured_payload(loaded, schema_name)
        if norm is not None:
            return norm, raw_text, None

    # (c) Balanced JSONDecoder.raw_decode skipping past decoded objects and keeping the final valid match
    decoder = json.JSONDecoder()
    search_pos = 0
    scanned = 0
    last_valid_norm: dict[str, Any] | None = None
    while scanned < MAX_JSON_SCAN_OFFSETS:
        brace_idx = scan_target.find("{", search_pos)
        if brace_idx == -1:
            break
        scanned += 1
        try:
            loaded, end_idx = decoder.raw_decode(scan_target, brace_idx)
        except ValueError:
            search_pos = brace_idx + 1
            continue
        search_pos = max(brace_idx + 1, end_idx)
        saw_valid_json = True
        if isinstance(loaded, Mapping):
            saw_json_object = True
        norm = _normalize_structured_payload(loaded, schema_name)
        if norm is not None:
            last_valid_norm = norm

    # Reverse-tail fallback when > MAX_JSON_SCAN_OFFSETS invalid '{' in leading prose preceded the tail JSON
    if last_valid_norm is None and scanned >= MAX_JSON_SCAN_OFFSETS:
        tail_end = len(scan_target)
        tail_scanned = 0
        while tail_scanned < MAX_JSON_SCAN_OFFSETS and tail_end > search_pos:
            brace_idx = scan_target.rfind("{", search_pos, tail_end)
            if brace_idx == -1:
                break
            tail_end = brace_idx
            tail_scanned += 1
            try:
                loaded, _end_idx = decoder.raw_decode(scan_target, brace_idx)
            except ValueError:
                continue
            saw_valid_json = True
            if isinstance(loaded, Mapping):
                saw_json_object = True
            norm = _normalize_structured_payload(loaded, schema_name)
            if norm is not None:
                last_valid_norm = norm
                break

    if last_valid_norm is not None:
        return last_valid_norm, raw_text, None
    if has_unclosed_think:
        return None, raw_text, _c.ERR_LLM_THINK_TRUNCATED
    if saw_json_object:
        return None, raw_text, _c.ERR_LLM_SCHEMA_INVALID
    if saw_valid_json:
        return None, raw_text, _c.ERR_LLM_NON_OBJECT_JSON
    if "{" in scan_target:
        return None, raw_text, _c.ERR_LLM_JSON_TRUNCATED
    return None, raw_text, _c.ERR_LLM_JSON_INVALID

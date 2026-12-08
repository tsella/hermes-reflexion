"""Zero-PII KPI & Iteration Latency Reporter (``/hermes-reflexion-stats`` & CLI).

Supports three execution surfaces from a single side-effect-safe core:
  1. In-session slash command ``/hermes-reflexion-stats [section] [flags]``
     (``restrict_export_to_data_dir=True``: confines ``--export`` strictly inside
     ``<data_dir>/exports/``, blocks ``--data-dir`` overrides, traversal, symlinks,
     and reserved store filenames).
  2. Hermes CLI subcommand ``hermes reflexion-stats [section] [flags]``.
  3. Standalone CLI ``python3 reporter.py [section] --data-dir <path> [flags]``.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn

try:
    from .constants import (
        DEFAULT_MEMORY_TTL_HOURS,
        DEFAULT_ROLLING_WINDOW,
        MAX_ROLLING_WINDOW,
        RESERVED_DATA_FILENAMES,
    )
except ImportError:
    try:
        from constants import (  # type: ignore[no-redef]
            DEFAULT_MEMORY_TTL_HOURS,
            DEFAULT_ROLLING_WINDOW,
            MAX_ROLLING_WINDOW,
            RESERVED_DATA_FILENAMES,
        )
    except ImportError:
        DEFAULT_MEMORY_TTL_HOURS = 72
        DEFAULT_ROLLING_WINDOW = 50
        MAX_ROLLING_WINDOW = 500
        RESERVED_DATA_FILENAMES = frozenset(
            {
                "episodic_memory.json",
                "telemetry.jsonl",
                "telemetry.jsonl.1",
                "kpi_snapshot.json",
                "state.json",
            }
        )

try:
    from .episodic_memory import EpisodicMemoryStore
    from .telemetry import TelemetryManager
except ImportError:
    from episodic_memory import EpisodicMemoryStore  # type: ignore[no-redef]
    from telemetry import TelemetryManager  # type: ignore[no-redef]


REPORT_SECTIONS: tuple[str, ...] = ("summary", "latency", "reasons", "memory", "report")
REPORT_FORMATS: tuple[str, ...] = ("text", "md", "json")


class _ArgParseError(ValueError):
    """Raised by ``_SilentArgumentParser.error`` instead of exiting or writing to stderr."""


class _HelpRequested(Exception):
    """Raised when ``-h`` / ``--help`` is parsed so callers return help text as a string."""

    def __init__(self, help_text: str) -> None:
        super().__init__(help_text)
        self.help_text = help_text


class _SilentArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that never calls ``sys.exit`` and never writes to stdout/stderr."""

    def error(self, message: str) -> NoReturn:
        raise _ArgParseError(message)

    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        if status == 0:
            raise _HelpRequested(self.format_help())
        raise _ArgParseError((message or "").strip() or "invalid arguments")

    def print_help(self, file: Any = None) -> str:  # type: ignore[override]
        return self.format_help()

    def print_usage(self, file: Any = None) -> str:  # type: ignore[override]
        return self.format_usage()

    def _print_message(self, message: str, file: Any = None) -> None:
        return None


def build_arg_parser(prog: str = "hermes reflexion-stats") -> _SilentArgumentParser:
    """Construct the silent argument parser shared across slash, Hermes CLI, and standalone CLI."""
    parser = _SilentArgumentParser(
        prog=prog,
        description=(
            "Inspect zero-PII Hermes Reflexion 8-state KPIs, stage/iteration latency, and memory stats."
        ),
        add_help=True,
    )
    parser.add_argument(
        "section",
        nargs="?",
        default="summary",
        choices=REPORT_SECTIONS,
        help="Report section to render: summary (default), latency, reasons, memory, or report.",
    )
    parser.add_argument(
        "--window",
        "-w",
        type=int,
        default=None,
        help=f"Rolling window W for recent KPIs & latency percentiles (default: {DEFAULT_ROLLING_WINDOW}).",
    )
    parser.add_argument(
        "--platform",
        "-p",
        type=str,
        default=None,
        help="Filter KPIs and latency metrics to a specific platform (e.g. telegram, cli, tui).",
    )
    parser.add_argument(
        "--format",
        "-f",
        dest="fmt",
        choices=REPORT_FORMATS,
        default=None,
        help="Output format: text, md, or json ('report' defaults to md; others default to text).",
    )
    parser.add_argument(
        "--export",
        "-o",
        type=str,
        default=None,
        help="Export rendered output to file (confined to <data_dir>/exports/ in slash commands).",
    )
    parser.add_argument(
        "--data-dir",
        type=str,
        default=None,
        help="Plugin data directory override (CLI only; disallowed in slash commands).",
    )
    return parser


def _is_reserved_filename(name: str) -> bool:
    low = (name or "").strip().casefold()
    if not low or low in {".", ".."}:
        return True
    reserved_folded = {item.casefold() for item in RESERVED_DATA_FILENAMES}
    return (
        low in reserved_folded
        or low.startswith("telemetry.jsonl.")
        or low.endswith(".lock")
        or ".corrupt." in low
    )


def _resolve_export_path(
    raw_export: str,
    *,
    default_data_dir: Path,
    restrict_to_data_dir: bool,
) -> tuple[Path | None, str | None]:
    """Validate and resolve ``--export`` destination, blocking traversal, symlinks, and store files."""
    raw = (raw_export or "").strip()
    if not raw or "\x00" in raw:
        return None, "Invalid export path."

    if restrict_to_data_dir:
        if raw.startswith("~"):
            return None, "Home-directory expansion ('~') is not permitted in sandboxed exports."
        raw_path = Path(raw)
        if ".." in raw_path.parts:
            return None, "Path traversal ('..') is not permitted in sandboxed exports."

        base_dir = Path(default_data_dir)
        if base_dir.is_symlink():
            return None, "Refusing to export through a symbolic link."
        try:
            data_root = base_dir.resolve()
        except OSError:
            return None, "Unable to resolve plugin data directory."

        raw_exports_dir = base_dir / "exports"
        root_exports_dir = data_root / "exports"
        if raw_exports_dir.is_symlink() or root_exports_dir.is_symlink():
            return None, "Refusing to export through a symbolic link."
        try:
            exports_root = root_exports_dir.resolve()
        except OSError:
            return None, "Unable to resolve sandboxed exports directory."
        if exports_root != root_exports_dir:
            return None, "Refusing to export through a symbolic link."

        if raw_path.is_absolute():
            rel: Path | None = None
            for allowed_prefix in (raw_exports_dir, exports_root):
                try:
                    rel = raw_path.relative_to(allowed_prefix)
                    break
                except ValueError:
                    continue
            if rel is None:
                return None, "Export path must stay inside the plugin data_dir/exports directory."
        else:
            if len(raw_path.parts) >= 2 and raw_path.parts[0] == "exports":
                rel = Path(*raw_path.parts[1:])
            else:
                rel = raw_path

        if not rel.parts or ".." in rel.parts:
            return None, "Export path must name a file inside data_dir/exports."

        # Check every intermediate segment and target for symlinks before resolving.
        cursor = exports_root
        for part in rel.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                return None, "Refusing to export through a symbolic link."

        try:
            resolved_parent = cursor.parent.resolve()
            resolved_target = resolved_parent / cursor.name
        except OSError:
            return None, "Unable to resolve export destination."

        if resolved_target.is_symlink():
            return None, "Refusing to export through a symbolic link."
        if resolved_target == exports_root or not resolved_target.is_relative_to(exports_root):
            return None, "Export path must stay inside the plugin data_dir/exports directory."
        if _is_reserved_filename(resolved_target.name):
            return None, f"Refusing to overwrite reserved plugin file '{resolved_target.name}'."
        if resolved_target.exists() and resolved_target.is_dir():
            return None, "Export path points to a directory."
        target = resolved_target
    else:
        raw_check = Path(raw)
        if raw_check.is_symlink():
            return None, "Refusing to export through a symbolic link."
        expanded = raw_check.expanduser()
        if expanded.is_symlink():
            return None, "Refusing to export through a symbolic link."
        abs_candidate = expanded if expanded.is_absolute() else (Path.cwd() / expanded)
        if abs_candidate.is_symlink() or abs_candidate.parent.is_symlink():
            return None, "Refusing to export through a symbolic link."
        try:
            resolved_parent = abs_candidate.parent.resolve()
            target = resolved_parent / abs_candidate.name
        except OSError:
            return None, "Unable to resolve export destination."
        if target.is_symlink():
            return None, "Refusing to export through a symbolic link."
        if _is_reserved_filename(target.name):
            return None, f"Refusing to overwrite reserved plugin file '{target.name}'."
        if target.exists() and target.is_dir():
            return None, "Export path points to a directory."

    try:
        from agent.file_safety import get_write_denied_error

        if get_write_denied_error(str(target)):
            return None, "Export destination is denied by Hermes file safety policy."
    except Exception:
        pass

    return target, None


def _atomic_write_export_text(path: Path, text: str, *, private_parent: bool) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise OSError("Refusing to write through symbolic link")
    path.parent.mkdir(parents=True, exist_ok=True)
    if private_parent:
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    if path.is_symlink() or path.parent.is_symlink():
        raise OSError("Refusing to write through symbolic link")

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if path.is_symlink():
            raise OSError("Refusing to overwrite symbolic link")
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _fmt_pct(val: float | None) -> str:
    if val is None:
        return "n/a"
    return f"{val * 100.0:.1f}%"


def _fmt_ms(val: Any) -> str:
    if val is None:
        return "0.00 ms"
    return f"{float(val):.2f} ms"


def _md_cell(val: Any) -> str:
    return str(val if val is not None else "").replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def build_report_bundle(
    *,
    data_dir: Path,
    window: int = DEFAULT_ROLLING_WINDOW,
    platform_filter: str | None = None,
    ttl_hours: int = DEFAULT_MEMORY_TTL_HOURS,
) -> dict[str, Any]:
    """Read KPI telemetry and episodic memory summaries sequentially without nested locks."""
    eff_window = min(MAX_ROLLING_WINDOW, max(1, int(window)))
    telemetry_mgr = TelemetryManager(data_dir)
    window_report = telemetry_mgr.compute_window_report(
        window=eff_window,
        platform_filter=platform_filter,
    )
    memory_store = EpisodicMemoryStore(Path(data_dir) / "episodic_memory.json")
    memory_stats = memory_store.summary_stats(ttl_hours=max(1, int(ttl_hours)))
    return {
        **window_report,
        "memory": memory_stats,
    }


def _select_json_section(bundle: Mapping[str, Any], *, section: str) -> dict[str, Any]:
    if section == "latency":
        return {
            "generated_at": bundle["generated_at"],
            "window": bundle["window"],
            "platform_filter": bundle["platform_filter"],
            "latency_ms": bundle["latency_ms"],
            "aux_tokens_total": bundle["aux_tokens_total"],
            "aux_stage_timeouts_total": bundle["aux_stage_timeouts_total"],
        }
    if section == "reasons":
        return {
            "generated_at": bundle["generated_at"],
            "window": bundle["window"],
            "platform_filter": bundle["platform_filter"],
            "by_reason_code": bundle["by_reason_code"],
            "window_by_reason_code": bundle["window_by_reason_code"],
            "skip_reasons": bundle["skip_reasons"],
            "window_skip_reasons": bundle["window_skip_reasons"],
            "by_platform": bundle["by_platform"],
        }
    if section == "memory":
        return {
            "generated_at": bundle["generated_at"],
            "memory": bundle["memory"],
        }
    return dict(bundle)


def _render_text_latency_lines(bundle: Mapping[str, Any]) -> list[str]:
    lat = bundle["latency_ms"]
    lines = [
        (
            f"Stage & Iteration Latency (last W={bundle['window']} evaluated turns, "
            f"samples={lat['sample_count']}):"
        ),
    ]
    for label, key in (
        ("total_ms   ", "total_ms"),
        ("tier1_ms   ", "tier1_ms"),
        ("verifier_ms", "verifier_ms"),
        ("iter_ms    ", "iter_ms"),
    ):
        stats = lat[key]
        lines.append(
            f"  {label}: mean={_fmt_ms(stats['mean'])} | p50={_fmt_ms(stats['p50'])} | "
            f"p95={_fmt_ms(stats['p95'])} | max={_fmt_ms(stats['max'])} (n={stats['count']})"
        )
    lines.append(
        f"  aux_tokens_total={bundle['aux_tokens_total']} | "
        f"aux_stage_timeouts_total={bundle['aux_stage_timeouts_total']} | "
        f"pre_verify_nudges_total={bundle['pre_verify_nudges_total']}"
    )
    return lines


def _render_text_reasons_lines(bundle: Mapping[str, Any]) -> list[str]:
    lines = ["Flag & Verification Reason Codes (cumulative / rolling window):"]
    cum_reasons: Mapping[str, int] = bundle["by_reason_code"]
    win_reasons: Mapping[str, int] = bundle["window_by_reason_code"]
    if cum_reasons:
        for code, count in sorted(cum_reasons.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"  - {code}: {count} (window: {win_reasons.get(code, 0)})")
    else:
        lines.append("  - none recorded")

    lines.append("")
    lines.append("Tier-0 Skip Reasons (cumulative / rolling window):")
    cum_skips: Mapping[str, int] = bundle["skip_reasons"]
    win_skips: Mapping[str, int] = bundle["window_skip_reasons"]
    if cum_skips:
        for code, count in sorted(cum_skips.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"  - {code}: {count} (window: {win_skips.get(code, 0)})")
    else:
        lines.append("  - none recorded")

    by_plat: Mapping[str, Mapping[str, int]] = bundle["by_platform"]
    if by_plat:
        lines.append("")
        lines.append("By Platform (evaluated / flagged / patched / skipped):")
        for plat, pk in sorted(by_plat.items()):
            lines.append(
                f"  - {plat}: evaluated={pk['evaluated']}, flagged={pk['flagged']}, "
                f"patched={pk['patched']}, reflected_only={pk['reflected_only']}, "
                f"rejected={pk['rejected']}, timeouts={pk['timeouts']}, "
                f"errors={pk['errors']}, skipped={pk['skipped']}"
            )
    return lines


def _render_text_memory_lines(bundle: Mapping[str, Any]) -> list[str]:
    mem = bundle["memory"]
    lines = [
        "Episodic Verbal Memory Store (zero-PII counts):",
        (
            f"  active_buckets={mem['active_buckets']} | "
            f"active_lessons={mem['active_lessons']} | "
            f"expired_lessons={mem['expired_lessons']}"
        ),
    ]
    by_code: Mapping[str, int] = mem.get("by_reason_code") or {}
    if by_code:
        lines.append("  active_lessons_by_reason_code:")
        for code, count in sorted(by_code.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"    - {code}: {count}")
    return lines


def render_text_report(bundle: Mapping[str, Any], *, section: str = "summary") -> str:
    """Render human-readable terminal text for the selected report section."""
    plat_label = bundle.get("platform_filter") or "all"
    header = f"Hermes Reflexion Telemetry (window W={bundle['window']}, platform={plat_label})"
    underline = "=" * len(header)

    if section == "latency":
        return "\n".join([header, underline, "", *_render_text_latency_lines(bundle)])
    if section == "reasons":
        return "\n".join([header, underline, "", *_render_text_reasons_lines(bundle)])
    if section == "memory":
        return "\n".join([header, underline, "", *_render_text_memory_lines(bundle)])

    ck = bundle["cumulative_kpis"]
    cr = bundle["cumulative_rates"]
    wk = bundle["window_kpis"]
    wr = bundle["window_rates"]
    part_label = "OK" if bundle["partition_valid"] else "INVALID"

    lines = [
        header,
        underline,
        "",
        f"Closed 8-State KPI Partition [invariant={part_label}]:",
        (
            f"  Cumulative : turns_seen={ck['turns_seen']} (evaluated={ck['evaluated']}, "
            f"skipped={ck['skipped']} [{_fmt_pct(cr['skip_rate'])}])"
        ),
        (
            f"               clean={ck['clean']} ({_fmt_pct(cr['clean_rate'])}) | "
            f"flagged={ck['flagged']} ({_fmt_pct(cr['flag_rate'])}) -> "
            f"patched={ck['patched']} ({_fmt_pct(cr['patch_rate_of_flagged'])}), "
            f"reflected_only={ck['reflected_only']}, rejected={ck['rejected']}"
        ),
        (
            f"               timeouts={ck['timeouts']} "
            f"(verifier={ck['verifier_timeout']}, reflector={ck['reflector_timeout']}) | "
            f"errors={ck['errors']} "
            f"(verifier={ck['verifier_error']}, reflector={ck['reflector_error']})"
        ),
        (
            f"  Window W={bundle['window']}: turns_seen={wk['turns_seen']} (evaluated={wk['evaluated']}, "
            f"skipped={wk['skipped']}) | clean={wk['clean']} ({_fmt_pct(wr['clean_rate'])}) | "
            f"flagged={wk['flagged']} ({_fmt_pct(wr['flag_rate'])}) | patched={wk['patched']} | "
            f"timeouts={wk['timeouts']} | errors={wk['errors']}"
        ),
        "",
        *_render_text_latency_lines(bundle),
        "",
        *_render_text_memory_lines(bundle),
    ]
    if section == "report":
        lines.extend(["", *_render_text_reasons_lines(bundle)])
    return "\n".join(lines)


def render_markdown_report(bundle: Mapping[str, Any], *, section: str = "report") -> str:
    """Render GitHub-Flavored Markdown report for the requested section."""
    plat_label = _md_cell(bundle.get("platform_filter") or "all")
    part_label = "VALID" if bundle["partition_valid"] else "INVALID"
    lines = [
        "# Hermes Reflexion Telemetry Report",
        "",
        f"- **Generated:** `{_md_cell(bundle['generated_at'])}`",
        f"- **Rolling Window:** `W = {bundle['window']}`",
        f"- **Platform Filter:** `{plat_label}`",
        f"- **KPI Partition Algebra:** `{part_label}`",
        "",
    ]

    if section in ("summary", "report"):
        ck = bundle["cumulative_kpis"]
        cr = bundle["cumulative_rates"]
        wk = bundle["window_kpis"]
        wr = bundle["window_rates"]
        lines.extend(
            [
                "## Closed 8-State KPI Partition",
                "",
                "| Counter | Cumulative | Rolling Window | Cumulative Rate | Window Rate |",
                "| :--- | ---: | ---: | ---: | ---: |",
                f"| `turns_seen` | {ck['turns_seen']} | {wk['turns_seen']} | — | — |",
                (
                    f"| `skipped` | {ck['skipped']} | {wk['skipped']} | "
                    f"{_fmt_pct(cr['skip_rate'])} | {_fmt_pct(wr['skip_rate'])} |"
                ),
                f"| `evaluated` | {ck['evaluated']} | {wk['evaluated']} | — | — |",
                (
                    f"| `clean` | {ck['clean']} | {wk['clean']} | "
                    f"{_fmt_pct(cr['clean_rate'])} | {_fmt_pct(wr['clean_rate'])} |"
                ),
                (
                    f"| `flagged` | {ck['flagged']} | {wk['flagged']} | "
                    f"{_fmt_pct(cr['flag_rate'])} | {_fmt_pct(wr['flag_rate'])} |"
                ),
                (
                    f"| `patched` | {ck['patched']} | {wk['patched']} | "
                    f"{_fmt_pct(cr['patch_rate_of_flagged'])} | "
                    f"{_fmt_pct(wr['patch_rate_of_flagged'])} |"
                ),
                f"| `reflected_only` | {ck['reflected_only']} | {wk['reflected_only']} | — | — |",
                f"| `rejected` | {ck['rejected']} | {wk['rejected']} | — | — |",
                (
                    f"| `timeouts` (`verifier` / `reflector`) | "
                    f"{ck['timeouts']} ({ck['verifier_timeout']} / {ck['reflector_timeout']}) | "
                    f"{wk['timeouts']} ({wk['verifier_timeout']} / {wk['reflector_timeout']}) | "
                    f"{_fmt_pct(cr['timeout_rate'])} | {_fmt_pct(wr['timeout_rate'])} |"
                ),
                (
                    f"| `errors` (`verifier` / `reflector`) | "
                    f"{ck['errors']} ({ck['verifier_error']} / {ck['reflector_error']}) | "
                    f"{wk['errors']} ({wk['verifier_error']} / {wk['reflector_error']}) | "
                    f"{_fmt_pct(cr['error_rate'])} | {_fmt_pct(wr['error_rate'])} |"
                ),
                "",
            ]
        )

    if section in ("summary", "latency", "report"):
        lat = bundle["latency_ms"]
        lines.extend(
            [
                f"## Stage & Iteration Latency (`samples = {lat['sample_count']}`)",
                "",
                "| Series | Count | Mean | p50 | p95 | Max |",
                "| :--- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for key in ("total_ms", "tier1_ms", "verifier_ms", "iter_ms"):
            st = lat[key]
            lines.append(
                f"| `{key}` | {st['count']} | {_fmt_ms(st['mean'])} | "
                f"{_fmt_ms(st['p50'])} | {_fmt_ms(st['p95'])} | {_fmt_ms(st['max'])} |"
            )
        lines.extend(
            [
                "",
                f"- **Aux LLM Tokens Total:** `{bundle['aux_tokens_total']}`",
                f"- **Non-Terminal Aux Stage Timeouts:** `{bundle['aux_stage_timeouts_total']}`",
                f"- **In-Turn `pre_verify` Retries:** `{bundle['pre_verify_nudges_total']}`",
                "",
            ]
        )

    if section in ("reasons", "report"):
        lines.extend(
            [
                "## Reason & Skip Codes",
                "",
                "| Kind | Code | Cumulative | Window |",
                "| :--- | :--- | ---: | ---: |",
            ]
        )
        has_rows = False
        for code, count in sorted(
            bundle["by_reason_code"].items(), key=lambda kv: (-kv[1], kv[0])
        ):
            has_rows = True
            win_c = bundle["window_by_reason_code"].get(code, 0)
            lines.append(f"| Flag | `{_md_cell(code)}` | {count} | {win_c} |")
        for code, count in sorted(
            bundle["skip_reasons"].items(), key=lambda kv: (-kv[1], kv[0])
        ):
            has_rows = True
            win_c = bundle["window_skip_reasons"].get(code, 0)
            lines.append(f"| Skip | `{_md_cell(code)}` | {count} | {win_c} |")
        if not has_rows:
            lines.append("| — | `NONE` | 0 | 0 |")
        lines.append("")

        by_plat: Mapping[str, Mapping[str, int]] = bundle["by_platform"]
        if by_plat:
            lines.extend(
                [
                    "## Platform Breakdown",
                    "",
                    (
                        "| Platform | Evaluated | Clean | Flagged | Patched | "
                        "Reflected Only | Rejected | Timeouts | Errors | Skipped |"
                    ),
                    "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
                ]
            )
            for plat, pk in sorted(by_plat.items()):
                lines.append(
                    f"| `{_md_cell(plat)}` | {pk['evaluated']} | {pk['clean']} | "
                    f"{pk['flagged']} | {pk['patched']} | {pk['reflected_only']} | "
                    f"{pk['rejected']} | {pk['timeouts']} | {pk['errors']} | {pk['skipped']} |"
                )
            lines.append("")

    if section in ("summary", "memory", "report"):
        mem = bundle["memory"]
        lines.extend(
            [
                "## Episodic Verbal Memory",
                "",
                f"- **Active Session Buckets:** `{mem['active_buckets']}`",
                f"- **Active Lessons:** `{mem['active_lessons']}`",
                f"- **Expired Lessons Pending Prune:** `{mem['expired_lessons']}`",
            ]
        )
        for code, count in sorted((mem.get("by_reason_code") or {}).items()):
            lines.append(f"  - `{_md_cell(code)}`: `{count}`")

    return "\n".join(lines).rstrip()


def run_report_command(
    argv: Sequence[str],
    *,
    default_data_dir: Path,
    default_window: int = DEFAULT_ROLLING_WINDOW,
    default_ttl_hours: int = DEFAULT_MEMORY_TTL_HOURS,
    restrict_export_to_data_dir: bool = False,
) -> str:
    """Parse arguments silently, render the requested telemetry view, and optionally export."""
    prog = "/hermes-reflexion-stats" if restrict_export_to_data_dir else "hermes reflexion-stats"
    parser = build_arg_parser(prog=prog)
    try:
        ns = parser.parse_args(list(argv))
    except _HelpRequested as exc:
        return exc.help_text.strip()
    except _ArgParseError as exc:
        return f"Invalid arguments: {exc}\n\n{parser.format_usage().strip()}"

    if ns.data_dir and restrict_export_to_data_dir:
        return "Error: --data-dir is only permitted in local CLI mode."

    if ns.data_dir and not restrict_export_to_data_dir:
        data_dir = Path(ns.data_dir).expanduser()
    else:
        data_dir = Path(default_data_dir)

    raw_window = int(ns.window) if ns.window is not None else int(default_window)
    eff_window = min(MAX_ROLLING_WINDOW, max(1, raw_window))
    bundle = build_report_bundle(
        data_dir=data_dir,
        window=eff_window,
        platform_filter=ns.platform,
        ttl_hours=default_ttl_hours,
    )

    fmt = ns.fmt or ("md" if ns.section == "report" else "text")
    if fmt == "json":
        rendered = json.dumps(
            _select_json_section(bundle, section=ns.section),
            indent=2,
            ensure_ascii=False,
        )
    elif fmt == "md":
        rendered = render_markdown_report(bundle, section=ns.section)
    else:
        rendered = render_text_report(bundle, section=ns.section)

    if ns.export:
        out_path, err = _resolve_export_path(
            ns.export,
            default_data_dir=data_dir,
            restrict_to_data_dir=restrict_export_to_data_dir,
        )
        if err or out_path is None:
            return f"Export rejected: {err}"
        try:
            _atomic_write_export_text(
                out_path,
                rendered + "\n",
                private_parent=restrict_export_to_data_dir,
            )
        except OSError as exc:
            return f"Export failed ({type(exc).__name__})."
        display_dest = (
            f"exports/{out_path.relative_to((Path(data_dir).resolve() / 'exports').resolve())}"
            if restrict_export_to_data_dir
            else str(out_path)
        )
        return f"Report exported to {display_dest}\n\n{rendered}"

    return rendered


def handle_slash_command(
    raw_args: str = "",
    *,
    default_data_dir: Path,
    default_window: int = DEFAULT_ROLLING_WINDOW,
    default_ttl_hours: int = DEFAULT_MEMORY_TTL_HOURS,
) -> str:
    """In-session ``/hermes-reflexion-stats`` handler with sandboxed ``data_dir/exports`` confinement."""
    try:
        argv = shlex.split(raw_args or "")
    except ValueError as exc:
        return f"Invalid arguments: {exc}"
    return run_report_command(
        argv,
        default_data_dir=Path(default_data_dir),
        default_window=default_window,
        default_ttl_hours=default_ttl_hours,
        restrict_export_to_data_dir=True,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Standalone CLI entrypoint (``python3 reporter.py report --data-dir ...``)."""
    args = list(sys.argv[1:] if argv is None else argv)
    parser = build_arg_parser(prog="reporter.py")
    try:
        ns = parser.parse_args(args)
    except _HelpRequested as exc:
        sys.stdout.write(exc.help_text)
        return 0
    except _ArgParseError as exc:
        sys.stderr.write(f"Error: {exc}\n{parser.format_usage()}")
        return 2

    target_data_dir = Path(ns.data_dir).expanduser() if ns.data_dir else Path.cwd()
    output = run_report_command(
        args,
        default_data_dir=target_data_dir,
        default_window=DEFAULT_ROLLING_WINDOW,
        restrict_export_to_data_dir=False,
    )
    if output.startswith(("Export rejected:", "Export failed", "Invalid arguments:")):
        sys.stderr.write(output + "\n")
        return 2
    sys.stdout.write(output + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

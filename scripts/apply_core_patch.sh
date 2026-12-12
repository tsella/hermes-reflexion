#!/usr/bin/env bash
set -euo pipefail

MODE="apply"
TARGET_DIR="${HERMES_AGENT_DIR:-${HOME}/.hermes/hermes-agent}"

SCRIPT_PATH="${BASH_SOURCE[0]}"
case "${SCRIPT_PATH}" in
  */*) SCRIPT_DIR="${SCRIPT_PATH%/*}" ;;
  *) SCRIPT_DIR="." ;;
esac

pushd "${SCRIPT_DIR}/.." >/dev/null
ABS_PATCH_1="${PWD}/patches/0001-hermes-core-plugin-edit-message.patch"
ABS_PATCH_2="${PWD}/patches/0002-hermes-core-turn-grounding.patch"
popd >/dev/null

print_usage() {
  cat <<'EOF'
Usage: apply_core_patch.sh [--apply | --check | --reverse] [--hermes-dir <dir>]

Options:
  --apply              Atomically apply the ordered Hermes core patch series
                       (0001, 0002) to the target checkout (default; idempotent).
  --check              Verify whether the patch series applies cleanly or is
                       already applied (supports unpatched, 0001-only, and 0001+0002).
  --reverse            Atomically revert applied patches in reverse order
                       (0002, then 0001) from the target checkout (idempotent).
  --hermes-dir <dir>   Target hermes-agent directory (defaults to $HERMES_AGENT_DIR
                       or $HOME/.hermes/hermes-agent).
  -h, --help           Show this help message and exit.
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --apply)
      MODE="apply"
      shift
      ;;
    --check)
      MODE="check"
      shift
      ;;
    --reverse)
      MODE="reverse"
      shift
      ;;
    --hermes-dir)
      if [ "$#" -lt 2 ] || [ -z "${2:-}" ]; then
        echo "Error: --hermes-dir requires a directory argument." >&2
        exit 2
      fi
      TARGET_DIR="$2"
      shift 2
      ;;
    --hermes-dir=*)
      TARGET_DIR="${1#--hermes-dir=}"
      if [ -z "${TARGET_DIR}" ]; then
        echo "Error: --hermes-dir requires a non-empty directory argument." >&2
        exit 2
      fi
      shift
      ;;
    -h|--help)
      print_usage
      exit 0
      ;;
    *)
      echo "Error: unknown argument: $1" >&2
      print_usage >&2
      exit 2
      ;;
  esac
done

if ! command -v git >/dev/null 2>&1; then
  echo "Error: git is required to apply the Hermes core patches." >&2
  exit 1
fi

if [ ! -f "${ABS_PATCH_1}" ]; then
  echo "Error: patch file not found: ${ABS_PATCH_1}" >&2
  exit 1
fi

if [ ! -f "${ABS_PATCH_2}" ]; then
  echo "Error: patch file not found: ${ABS_PATCH_2}" >&2
  exit 1
fi

if [ ! -d "${TARGET_DIR}" ]; then
  echo "Error: Hermes agent directory not found: ${TARGET_DIR}" >&2
  exit 1
fi

if [ ! -f "${TARGET_DIR}/hermes_cli/plugins_context.py" ]; then
  echo "Error: ${TARGET_DIR} does not appear to be a hermes-agent checkout." >&2
  exit 1
fi

# Pre-classify checkout state without mutating any working-tree files.
BOTH_FWD_OK=0
if git -C "${TARGET_DIR}" apply --check "${ABS_PATCH_1}" "${ABS_PATCH_2}" >/dev/null 2>&1; then
  BOTH_FWD_OK=1
fi

BOTH_REV_OK=0
if git -C "${TARGET_DIR}" apply --reverse --check "${ABS_PATCH_2}" "${ABS_PATCH_1}" >/dev/null 2>&1; then
  BOTH_REV_OK=1
fi

P1_REV_OK=0
if git -C "${TARGET_DIR}" apply --reverse --check "${ABS_PATCH_1}" >/dev/null 2>&1; then
  P1_REV_OK=1
fi

P2_FWD_OK=0
if git -C "${TARGET_DIR}" apply --check "${ABS_PATCH_2}" >/dev/null 2>&1; then
  P2_FWD_OK=1
fi

P2_REV_OK=0
if git -C "${TARGET_DIR}" apply --reverse --check "${ABS_PATCH_2}" >/dev/null 2>&1; then
  P2_REV_OK=1
fi

case "${MODE}" in
  check)
    if [ "${BOTH_REV_OK}" -eq 1 ]; then
      echo "OK: patches 0001 and 0002 are already applied to ${TARGET_DIR}."
      exit 0
    fi
    if [ "${P1_REV_OK}" -eq 1 ] && [ "${P2_REV_OK}" -eq 0 ] && [ "${P2_FWD_OK}" -eq 1 ]; then
      echo "OK: patch 0001 is already applied and patch 0002 can be applied cleanly to ${TARGET_DIR}."
      exit 0
    fi
    if [ "${BOTH_FWD_OK}" -eq 1 ] && [ "${P1_REV_OK}" -eq 0 ] && [ "${P2_REV_OK}" -eq 0 ]; then
      echo "OK: patches 0001 and 0002 can be applied cleanly to ${TARGET_DIR}."
      exit 0
    fi
    if [ "${P2_REV_OK}" -eq 1 ]; then
      echo "Error: out-of-order or conflicting patch state in ${TARGET_DIR} (0002 applied, 0001 not cleanly reversible)." >&2
      git -C "${TARGET_DIR}" apply --reverse --check "${ABS_PATCH_2}" "${ABS_PATCH_1}" || true
      exit 1
    fi
    if [ "${P1_REV_OK}" -eq 1 ]; then
      echo "Error: patch 0001 is applied, but patch 0002 cannot be applied cleanly to ${TARGET_DIR}." >&2
      git -C "${TARGET_DIR}" apply --check "${ABS_PATCH_2}" || true
      exit 1
    fi
    echo "Error: patch series (0001, 0002) cannot be applied cleanly to ${TARGET_DIR}." >&2
    git -C "${TARGET_DIR}" apply --check "${ABS_PATCH_1}" "${ABS_PATCH_2}" || true
    exit 1
    ;;
  apply)
    if [ "${BOTH_REV_OK}" -eq 1 ]; then
      echo "OK: patches 0001 and 0002 already applied to ${TARGET_DIR}; nothing to do."
      exit 0
    fi
    if [ "${P1_REV_OK}" -eq 1 ] && [ "${P2_REV_OK}" -eq 0 ] && [ "${P2_FWD_OK}" -eq 1 ]; then
      git -C "${TARGET_DIR}" apply --check "${ABS_PATCH_2}"
      git -C "${TARGET_DIR}" apply "${ABS_PATCH_2}"
      echo "OK: patch 0001 already applied; patch 0002 applied to ${TARGET_DIR}."
      exit 0
    fi
    if [ "${BOTH_FWD_OK}" -eq 1 ] && [ "${P1_REV_OK}" -eq 0 ] && [ "${P2_REV_OK}" -eq 0 ]; then
      git -C "${TARGET_DIR}" apply --check "${ABS_PATCH_1}" "${ABS_PATCH_2}"
      git -C "${TARGET_DIR}" apply "${ABS_PATCH_1}" "${ABS_PATCH_2}"
      echo "OK: patches 0001 and 0002 applied to ${TARGET_DIR}."
      exit 0
    fi
    if [ "${P2_REV_OK}" -eq 1 ]; then
      echo "Error: out-of-order or conflicting patch state in ${TARGET_DIR} (0002 applied without reversible 0001)." >&2
      git -C "${TARGET_DIR}" apply --reverse --check "${ABS_PATCH_2}" "${ABS_PATCH_1}" || true
      exit 1
    fi
    if [ "${P1_REV_OK}" -eq 1 ]; then
      echo "Error: patch 0001 is applied, but patch 0002 conflicts with ${TARGET_DIR}; no changes made." >&2
      git -C "${TARGET_DIR}" apply --check "${ABS_PATCH_2}" || true
      exit 1
    fi
    echo "Error: patch series (0001, 0002) cannot be applied cleanly to ${TARGET_DIR}; no changes made." >&2
    git -C "${TARGET_DIR}" apply --check "${ABS_PATCH_1}" "${ABS_PATCH_2}" || true
    exit 1
    ;;
  reverse)
    if [ "${BOTH_REV_OK}" -eq 1 ]; then
      git -C "${TARGET_DIR}" apply --reverse --check "${ABS_PATCH_2}" "${ABS_PATCH_1}"
      git -C "${TARGET_DIR}" apply --reverse "${ABS_PATCH_2}" "${ABS_PATCH_1}"
      echo "OK: patches 0002 and 0001 reversed from ${TARGET_DIR}."
      exit 0
    fi
    if [ "${P1_REV_OK}" -eq 1 ] && [ "${P2_REV_OK}" -eq 0 ] && [ ! -f "${TARGET_DIR}/agent/turn_grounding.py" ]; then
      git -C "${TARGET_DIR}" apply --reverse --check "${ABS_PATCH_1}"
      git -C "${TARGET_DIR}" apply --reverse "${ABS_PATCH_1}"
      echo "OK: patch 0002 not applied; patch 0001 reversed from ${TARGET_DIR}."
      exit 0
    fi
    if [ "${BOTH_FWD_OK}" -eq 1 ] && [ "${P1_REV_OK}" -eq 0 ] && [ "${P2_REV_OK}" -eq 0 ]; then
      echo "OK: patches 0001 and 0002 are not applied to ${TARGET_DIR}; nothing to reverse."
      exit 0
    fi
    echo "Error: patch series cannot be cleanly reversed from ${TARGET_DIR}; no changes made." >&2
    git -C "${TARGET_DIR}" apply --reverse --check "${ABS_PATCH_2}" "${ABS_PATCH_1}" || true
    exit 1
    ;;
esac

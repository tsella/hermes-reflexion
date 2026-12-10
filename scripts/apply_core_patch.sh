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
ABS_PATCH_FILE="${PWD}/patches/0001-hermes-core-plugin-edit-message.patch"
popd >/dev/null

print_usage() {
  cat <<'EOF'
Usage: apply_core_patch.sh [--apply | --check | --reverse] [--hermes-dir <dir>]

Options:
  --apply              Apply the Hermes core inline-edit patch (default; idempotent).
  --check              Verify whether the patch applies cleanly (or is already applied).
  --reverse            Revert the patch from the target Hermes checkout (idempotent).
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
  echo "Error: git is required to apply the Hermes core patch." >&2
  exit 1
fi

if [ ! -f "${ABS_PATCH_FILE}" ]; then
  echo "Error: patch file not found: ${ABS_PATCH_FILE}" >&2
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

case "${MODE}" in
  check)
    if git -C "${TARGET_DIR}" apply --check "${ABS_PATCH_FILE}" >/dev/null 2>&1; then
      echo "OK: patch can be applied cleanly to ${TARGET_DIR}."
      exit 0
    fi
    if git -C "${TARGET_DIR}" apply --reverse --check "${ABS_PATCH_FILE}" >/dev/null 2>&1; then
      echo "OK: patch is already applied to ${TARGET_DIR}."
      exit 0
    fi
    echo "Error: patch cannot be applied cleanly to ${TARGET_DIR}." >&2
    git -C "${TARGET_DIR}" apply --check "${ABS_PATCH_FILE}"
    exit 1
    ;;
  apply)
    if git -C "${TARGET_DIR}" apply --reverse --check "${ABS_PATCH_FILE}" >/dev/null 2>&1; then
      echo "OK: patch already applied to ${TARGET_DIR}; nothing to do."
      exit 0
    fi
    git -C "${TARGET_DIR}" apply --check "${ABS_PATCH_FILE}"
    git -C "${TARGET_DIR}" apply "${ABS_PATCH_FILE}"
    echo "OK: patch applied to ${TARGET_DIR}."
    exit 0
    ;;
  reverse)
    if git -C "${TARGET_DIR}" apply --reverse --check "${ABS_PATCH_FILE}" >/dev/null 2>&1; then
      git -C "${TARGET_DIR}" apply --reverse "${ABS_PATCH_FILE}"
      echo "OK: patch reversed from ${TARGET_DIR}."
      exit 0
    fi
    if git -C "${TARGET_DIR}" apply --check "${ABS_PATCH_FILE}" >/dev/null 2>&1; then
      echo "OK: patch is not applied to ${TARGET_DIR}; nothing to reverse."
      exit 0
    fi
    echo "Error: patch cannot be cleanly reversed from ${TARGET_DIR}." >&2
    git -C "${TARGET_DIR}" apply --reverse --check "${ABS_PATCH_FILE}"
    exit 1
    ;;
esac

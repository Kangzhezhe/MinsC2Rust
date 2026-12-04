#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ -z "${PYTHON_BIN:-}" ]]; then
  if [[ -x "${ROOT_DIR}/.venv/bin/python" ]]; then
    PYTHON_BIN="${ROOT_DIR}/.venv/bin/python"
  else
    PYTHON_BIN="$(command -v python3)"
  fi
fi

cd "${ROOT_DIR}"
output_root="${ROOT_DIR}/Output/arraylist_smoke_current"
base_config="${ROOT_DIR}/configs/config.ini"
if [[ ! -f "$base_config" ]]; then
  printf '%s\n' 'Copy configs/config.example.ini to configs/config.ini and configure the model before running smoke.' >&2
  exit 1
fi

cmake -S benchmarks/arraylist -B benchmarks/arraylist/build -DCMAKE_EXPORT_COMPILE_COMMANDS=ON

reference_args=()
reference_output="${SMOKE_REFERENCE_OUTPUT:-}"
if [[ -n "$reference_output" ]]; then
  reference_args=(--reference-output "$reference_output")
fi

"${PYTHON_BIN}" Tool/Tool_py/smoke_runner.py run-arraylist-reference-smoke \
  --tool-py-root Tool/Tool_py \
  --base-config "$base_config" \
  --derived-config "$output_root/smoke.ini" \
  --output-root "$output_root" \
  "${reference_args[@]}" \
  --clean-output

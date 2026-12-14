#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
export QUANTDESK_DISABLE_CATCHUP="${QUANTDESK_DISABLE_CATCHUP:-1}"
export PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}"
V=workstation/.venv
if [[ ! -x "$V/bin/python" ]]; then
  "${PYTHON:-python3.11}" -m venv "$V"
fi
if [[ ! -f "$V/.ready" || workstation/requirements.txt -nt "$V/.ready" ]] || ! "$V/bin/python" -c 'import pypdf' 2>/dev/null; then
  "$V/bin/python" -m pip install -r workstation/requirements.txt
  touch "$V/.ready"
fi
if [[ "${1:-}" == "timelines" ]]; then
  shift
  exec "$V/bin/python" -m workstation.data_layer.constituents "$@"
fi
if [[ "${1:-}" == "data-center" ]]; then
  shift
  exec "$V/bin/python" -m workstation.data_layer.data_center "$@"
fi
if [[ "${1:-}" == "issuers" ]]; then
  shift
  exec "$V/bin/python" -m workstation.data_layer.issuer_ledger "$@"
fi
if [[ "${1:-}" == "evidence" ]]; then
  shift
  exec "$V/bin/python" -m workstation.data_layer.nse_evidence "$@"
fi
if [[ "${1:-}" == "v2" ]]; then
  shift
  exec "$V/bin/python" -m workstation.research_v2 "$@"
fi
if [[ "${1:-}" == "focus" ]]; then
  shift
  exec "$V/bin/python" -m workstation.data_layer.focus "$@"
fi
if [[ "${1:-}" == "portfolio" ]]; then
  shift
  exec "$V/bin/python" -m workstation.portfolio_replay "$@"
fi
if [[ "${1:-}" == "daily" ]]; then
  shift
  exec "$V/bin/python" -m workstation.data_layer.daily "$@"
fi
(
  cd workstation/frontend
  if [[ ! -f dist/index.html ]] || [[ -n "$(find src index.html package*.json postcss.config.cjs tailwind.config.cjs tsconfig.json -newer dist/index.html -print -quit)" ]]; then
    if [[ ! -x node_modules/.bin/vite || package-lock.json -nt node_modules/.package-lock.json ]]; then
      npm ci --include=dev --no-audit --no-fund
    fi
    npm run build
  fi
)
if [[ "${1:-}" == "scan" ]]; then
  shift
  exec "$V/bin/python" -m workstation.discovery "$@"
fi
if [[ $# -eq 0 ]]; then
  exec "$V/bin/python" -u -m workstation.data_layer.focus_start
fi
[[ "$1" == "--full" ]] || { echo 'Use timelines, data-center, focus, issuers, evidence, v2, scan, portfolio, daily or --full' >&2; exit 2; }
exec "$V/bin/python" -m uvicorn workstation.api:app --host 127.0.0.1 --port "${PORT:-8767}"

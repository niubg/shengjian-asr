#!/usr/bin/env bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
if [[ -f .env ]]; then
  set -a
  source .env
  set +a
fi
if [[ "${ASR_HOST:-127.0.0.1}" != 127.0.0.1 && "${ASR_HOST:-}" != ::1 ]]; then
  if [[ -z "${ASR_ACCESS_KEY:-}" || -z "${ASR_ORIGIN:-}" ]]; then
    printf '%s\n' '非环回监听需要设置 ASR_ACCESS_KEY 和 ASR_ORIGIN。' >&2
    exit 1
  fi
fi
runtime=python
if [[ -z "${VIRTUAL_ENV:-}" && -x .venv/bin/python ]]; then
  runtime=.venv/bin/python
fi
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-2}"
exec "$runtime" -m uvicorn asr_system.app:app --host "${ASR_HOST:-127.0.0.1}" --port "${ASR_PORT:-8000}" \
  --workers 1 --ws websockets --ws-max-size 262144 --ws-max-queue 8 --ws-per-message-deflate false

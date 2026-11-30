#!/usr/bin/env bash
set -euo pipefail
stage=bootstrap
trap 'printf "Isolated qualification stopped during %s\n" "$stage"' ERR
[[ "${GITHUB_RUN_ATTEMPT:-}" == 1 && "${MEMO_PHASE1010_JOB:-}" =~ ^[a-f0-9-]{36}$ ]]
export MEMO_PHASE1010_WORK="$RUNNER_TEMP/phase1010"
work="$MEMO_PHASE1010_WORK"
umask 077

isolated() (
  unset SUPABASE_URL SUPABASE_SECRET_KEY OPENAI_API_KEY MEMO_LUNA_TRIAL_AUTHORIZATION
  unset MEMO_PHASE107_WORKER_TOKEN MEMO_PHASE1010_TEACHER_DECISIONS MEMO_PHASE108_GOLD_EXAMPLES
  # Match the official Supabase Actions setup for this pinned CLI version.
  export SUPABASE_INTERNAL_IMAGE_REGISTRY=ghcr.io
  npm exec --yes --package=supabase@2.98.0 -- supabase --yes --agent no --workdir "$work/project" "$@"
)
cleanup() {
  if [[ -f "$work/edge.pid" ]]; then kill "$(cat "$work/edge.pid")" 2>/dev/null || true; fi
  if [[ -f "$work/browser-server.pid" ]]; then kill "$(cat "$work/browser-server.pid")" 2>/dev/null || true; fi
  isolated stop --no-backup > "$work/stop.log" 2>&1 || true
}
local_credentials() {
  source "$work/local.env"
  export MEMO_PHASE1010_LOCAL_URL="$API_URL"
  export MEMO_PHASE1010_LOCAL_ADMIN="${SECRET_KEY:-$SERVICE_ROLE_KEY}"
  export MEMO_PHASE1010_LOCAL_PUBLIC="${PUBLISHABLE_KEY:-$ANON_KEY}"
  [[ "$MEMO_PHASE1010_LOCAL_URL" == 'http://127.0.0.1:54321' ]]
}
bootstrap_failure() {
  python - "$1" <<'PY'
import sys
from pathlib import Path

log = Path(sys.argv[1]).read_text(errors="replace").casefold()
for marker, label in {"toomanyrequests": "image registry rate limit", "no space left": "runner storage full",
                      "port is already allocated": "isolated port occupied", "sqlstate": "database initialization failed"}.items():
    if marker in log:
        print("Private stack bootstrap: " + label)
PY
}
case "${1:-initial}" in
  cleanup) if [[ -d "$work/project" ]]; then cleanup; fi; exit 0 ;;
  review)
    local_credentials
    if [[ $(cat "$work/job-status") == needs_review ]]; then
      python -m acceptance.phase1010.browser review || echo 'Browser review stopped before all review checks completed.'
      if [[ -f "$work/resume-ready" ]]; then python -m acceptance.phase1010.execute recheck; fi
    fi
    if [[ $(cat "$work/job-status") == complete ]]; then
      python -m acceptance.phase1010.browser download || echo 'Browser download verification did not finish.'
    fi
    python -m acceptance.phase1010.execute browser-evidence
    if [[ -n "${MEMO_PHASE1013_REPLAY_RUN:-}" ]] &&
       [[ ! -f "$work/browser-download.docx" || ! -f "$work/browser-download.pdf" ]]; then
      echo 'The saved browser rehearsal did not download both files.'
      exit 1
    fi
    exit 0 ;;
esac

mkdir "$work"
stage=source-verification
python -m acceptance.phase1010.isolate "$work/project"
python -m acceptance.phase1010.execute source
stage=supabase-startup
if ! isolated start -x studio,imgproxy,realtime,logflare,vector,postgres-meta,supavisor,edge-runtime > "$work/start.log" 2>&1; then
  bootstrap_failure "$work/start.log"
  echo 'Isolated Supabase did not initialise.'
  exit 1
fi
isolated status -o env > "$work/local.env" 2> "$work/status.log"
local_credentials

# Supply only isolated credentials and a transport marker to the local Edge runtime.
{
  printf 'GITHUB_TOKEN=isolated-transport-only\nGITHUB_REF=isolated-phase1010\n'
  printf 'MEMO_PHASE1010_JOB=%s\n' "$MEMO_PHASE1010_JOB"
} > "$work/edge.env"
isolated functions serve --env-file "$work/edge.env" > "$work/edge.log" 2>&1 < /dev/null &
echo "$!" > "$work/edge.pid"
stage=frontend-dependencies
npm ci --prefix web --no-audit --no-fund > "$work/web-install.log" 2>&1
stage=dispatch-preflight
for attempt in $(seq 1 75); do
  [[ $(curl --max-time 4 -s -o /dev/null -w '%{http_code}' -X OPTIONS \
    -H 'Origin: http://127.0.0.1:5173' -H 'Access-Control-Request-Method: POST' \
    "$API_URL/functions/v1/dispatch-memo") =~ ^20[04]$ ]] && break
  if [[ "$attempt" == 75 ]]; then
    bootstrap_failure "$work/edge.log"
    echo 'Isolated authenticated dispatch route did not start.'
    exit 1
  fi
  sleep 2
done
stage=browser-tooling
python -m pip install --disable-pip-version-check 'playwright==1.56.0' > "$work/browser-install.log" 2>&1
command -v google-chrome > /dev/null
stage=browser-authentication
node acceptance/phase1010/upload.mjs --browser-setup
VITE_SUPABASE_URL="$MEMO_PHASE1010_LOCAL_URL" VITE_SUPABASE_PUBLISHABLE_KEY="$MEMO_PHASE1010_LOCAL_PUBLIC" \
  npm run dev --prefix web -- --host 127.0.0.1 --port 5173 --strictPort > "$work/browser-server.log" 2>&1 &
echo "$!" > "$work/browser-server.pid"
for attempt in $(seq 1 30); do
  curl --max-time 2 --fail --silent -o /dev/null http://127.0.0.1:5173/PBHS_MEMO_CONVERTER/teacher-app/ && break
  sleep 2
done
stage=browser-upload
python -m acceptance.phase1010.browser upload
stage=worker-conversion
python -m acceptance.phase1010.execute convert

#!/usr/bin/env bash
# Launch the lead-time risk agent's web UI locally.
#
#   ./run.sh                 # with Claude if ANTHROPIC_API_KEY is set (env or .env), else demo mode
#   ./run.sh --demo          # scripted stand-in for the model, no API key needed
#   ./run.sh --reset-data    # rebuild the sample database first (clears recorded actions)
#   ./run.sh --port 9000     # any other option is passed to `lrisk.cli serve` (see --help)
#
# It finds a Python 3.10+ interpreter, builds data/lrisk.db if it is missing or out of date,
# then starts the server and opens your browser. Ctrl+C stops it.
set -euo pipefail

cd "$(dirname "$0")"
DB="data/lrisk.db"

# ---- pick Python 3.10+ (macOS's built-in python3 is 3.9, which is too old)
PY=""
for cand in "${PYTHON:-}" python3 python3.14 python3.13 python3.12 python3.11 python3.10 \
            /opt/homebrew/bin/python3 /usr/local/bin/python3; do
  [ -n "$cand" ] || continue
  command -v "$cand" >/dev/null 2>&1 || continue
  if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
    PY="$cand"; break
  fi
done
if [ -z "$PY" ]; then
  echo "Python 3.10 or newer is required. Install it (e.g. 'brew install python') or set PYTHON=/path/to/python3." >&2
  exit 1
fi

# ---- options this script handles itself; everything else goes to the server
DEMO=0; RESET=0; PASS=()
for arg in "$@"; do
  case "$arg" in
    --demo) DEMO=1 ;;
    --reset-data) RESET=1 ;;
    -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; echo; exec "$PY" -m lrisk.cli serve --help ;;
    *) PASS+=("$arg") ;;
  esac
done

# ---- API key: environment first, then a local .env (only the two keys we use; nothing is executed)
if [ -z "${ANTHROPIC_API_KEY:-}" ] && [ -f .env ]; then
  while IFS='=' read -r key value; do
    value="${value%\"}"; value="${value#\"}"; value="${value%\'}"; value="${value#\'}"
    case "$key" in
      ANTHROPIC_API_KEY) export ANTHROPIC_API_KEY="$value" ;;
      LRISK_MODEL) export LRISK_MODEL="$value" ;;
    esac
  done < <(grep -E '^(ANTHROPIC_API_KEY|LRISK_MODEL)=' .env || true)
fi
if [ "$DEMO" -eq 0 ] && [ -z "${ANTHROPIC_API_KEY:-}" ]; then
  echo "No ANTHROPIC_API_KEY found (environment or .env), so starting in demo mode."
  echo "To use Claude: export ANTHROPIC_API_KEY=... or put ANTHROPIC_API_KEY=... in .env, then rerun."
  DEMO=1
fi

# ---- sample data: build if missing, rebuild if asked or if the schema is out of date
needs_init() {
  [ "$RESET" -eq 1 ] && return 0
  [ -f "$DB" ] || return 0
  "$PY" -c "from lrisk.core.db import require_schema; require_schema('$DB')" >/dev/null 2>&1 && return 1
  echo "The database at $DB was built by an older version; rebuilding it."
  return 0
}
if needs_init; then
  "$PY" -m lrisk.cli init --db "$DB"
fi

ARGS=(--db "$DB")
[ "$DEMO" -eq 1 ] && ARGS+=(--demo)
echo "Using $("$PY" --version) at $(command -v "$PY")"
exec "$PY" -m lrisk.cli serve "${ARGS[@]}" ${PASS[@]+"${PASS[@]}"}

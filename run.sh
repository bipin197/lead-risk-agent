#!/usr/bin/env bash
# Launch the lead-time risk agent's web UI locally.
#
#   ./run.sh                 # with the model set up in .env or the environment (any vendor), else demo mode
#   ./run.sh --demo          # scripted stand-in for the model, no API key needed
#   ./run.sh --reset-data    # rebuild the sample database first (clears recorded actions)
#   ./run.sh --pull-data     # use the databases kept on GitHub (the "data" release) instead of local ones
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
DEMO=0; RESET=0; PULL=0; PASS=()
for arg in "$@"; do
  case "$arg" in
    --demo) DEMO=1 ;;
    --reset-data) RESET=1 ;;
    --pull-data) PULL=1 ;;
    -h|--help) sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'; echo; exec "$PY" -m lrisk.cli serve --help ;;
    *) PASS+=("$arg") ;;
  esac
done

# ---- model: any vendor (see README "Choosing a model"). Python reads .env as plain text, never executes it.
if [ "$DEMO" -eq 0 ]; then
  PROBLEM="$("$PY" -c 'from lrisk.config import load_dotenv; load_dotenv()
from lrisk.agent.llm import llm_settings
try:
    print(llm_settings().problem() or "")
except RuntimeError as e:
    print(e)' 2>&1 | tail -1 || true)"   # a failure here must not end the script silently
  if [ -n "$PROBLEM" ]; then
    echo "No model is set up ($PROBLEM), so starting in demo mode."
    echo "To use a real model, put its settings in .env (see README, 'Choosing a model'), then rerun."
    DEMO=1
  fi
fi

# ---- databases from GitHub, if asked; local copies are backed up first, never silently replaced
if [ "$PULL" -eq 1 ]; then
  command -v gh >/dev/null 2>&1 || { echo "--pull-data needs the GitHub CLI (gh): brew install gh, then gh auth login." >&2; exit 1; }
  if ls data/*.db >/dev/null 2>&1; then
    BK="data/backup-$(date +%Y%m%d-%H%M%S)"
    mkdir -p "$BK" && cp data/*.db "$BK"/ && echo "Backed up the local databases to $BK"
  fi
  bash .github/scripts/datastore.sh pull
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

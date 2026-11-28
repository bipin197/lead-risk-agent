#!/usr/bin/env bash
# Keeps the databases between automated runs, as files on a GitHub release named "data".
# Public data only: the repository is public, so anyone can download these files.
#
#   .github/scripts/datastore.sh pull    # download data/*.db from the release (none yet: start fresh)
#   .github/scripts/datastore.sh push    # upload data/*.db to the release, replacing the old copies
#
# Needs the GitHub CLI (gh), signed in or with GH_TOKEN set, run from inside the repository.
set -euo pipefail
TAG="data"
FILES=(lrisk.db usaid.db)

case "${1:-}" in
  pull)
    mkdir -p data
    if ! gh release view "$TAG" >/dev/null 2>&1; then
      echo "No '$TAG' release yet: starting from fresh databases."
      exit 0
    fi
    for f in "${FILES[@]}"; do
      if gh release download "$TAG" --pattern "$f" --dir data --clobber 2>/dev/null; then
        echo "pulled data/$f"
      else
        echo "no $f on the release yet"
      fi
    done
    ;;
  push)
    if ! gh release view "$TAG" >/dev/null 2>&1; then
      gh release create "$TAG" --title "Data snapshots" --prerelease --latest=false \
        --notes "Database files kept between automated runs (public data only). Updated by the Data workflows; do not edit by hand."
    fi
    for f in "${FILES[@]}"; do
      if [ -f "data/$f" ]; then
        gh release upload "$TAG" "data/$f" --clobber
        echo "pushed data/$f"
      fi
    done
    ;;
  *)
    echo "usage: $0 pull|push" >&2
    exit 2
    ;;
esac

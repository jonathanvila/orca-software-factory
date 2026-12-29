#!/usr/bin/env bash
set -euo pipefail
fail=0
for cmd in orca-ide opencode git jq python3 sha256sum; do
  if command -v "$cmd" >/dev/null 2>&1; then
    printf 'OK   %-12s %s\n' "$cmd" "$(command -v "$cmd")"
  else
    printf 'MISS %-12s\n' "$cmd"; fail=1
  fi
done
if command -v orca-ide >/dev/null 2>&1; then orca-ide --version || true; fi
if command -v opencode >/dev/null 2>&1; then opencode --version || true; fi
if command -v orca-ide >/dev/null 2>&1; then orca-ide agent installed || true; fi
exit "$fail"

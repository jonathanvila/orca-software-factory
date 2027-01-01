#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=factory-common.sh
source "$ROOT/scripts/factory-common.sh"

fail=0
for cmd in opencode git jq python3 sha256sum; do
  if command -v "$cmd" >/dev/null 2>&1; then
    printf 'OK   %-12s %s\n' "$cmd" "$(command -v "$cmd")"
  else
    printf 'MISS %-12s\n' "$cmd"; fail=1
  fi
done
factory_load_env
if factory_resolve_orca_cli 2>/dev/null; then
  printf 'OK   %-12s %s\n' "orca-cli" "$(command -v "$FACTORY_ORCA_CLI")"
  "$FACTORY_ORCA_CLI" --version || true
  "$FACTORY_ORCA_CLI" agent installed || true

  # Configured worker agent: FACTORY_AGENT_CLI or agent_cli from models.yaml.
  agent="${FACTORY_AGENT_CLI:-}"
  if [[ -z "$agent" && -f "$ROOT/factory-spec/models.yaml" ]]; then
    agent="$(sed -n 's/^agent_cli:[[:space:]]*//p' "$ROOT/factory-spec/models.yaml" | head -1 | sed "s/[\"']//g" | tr -d '[:space:]')"
  fi
  agent="${agent:-opencode2}"
  if command -v jq >/dev/null 2>&1; then
    installed_ids=""
    if agent_json="$("$FACTORY_ORCA_CLI" agent installed --json 2>/dev/null)"; then
      installed_ids="$(printf '%s' "$agent_json" | jq -r '(.result.agents // .agents // .)[]? | .id // empty' 2>/dev/null || true)"
    fi
    if [[ -n "$installed_ids" ]] && printf '%s\n' "$installed_ids" | grep -qx "$agent"; then
      printf 'OK   %-12s %s\n' "agent" "$agent"
    else
      printf 'MISS %-12s %s (installed: %s)\n' "agent" "$agent" "$(printf '%s' "$installed_ids" | tr '\n' ' ')"
      echo "  hint: set FACTORY_AGENT_CLI in config/factory.env to an installed agent" >&2
      fail=1
    fi
    # Mirror of AGENTS_WITH_MODEL_SELECTION in scripts/factory_coordinator.py.
    case " claude codex copilot cursor antigravity grok muse omp opencode opencode2 pi dsh " in
      *" $agent "*) printf '     %-12s takes per-role --model selection\n' "" ;;
      *)            printf '     %-12s uses its own configured model (models.yaml role models ignored)\n' "" ;;
    esac
  fi
else
  printf 'MISS %-12s\n' "orca-cli"
  factory_resolve_orca_cli || true
  fail=1
fi
if command -v opencode >/dev/null 2>&1; then opencode --version || true; fi
exit "$fail"

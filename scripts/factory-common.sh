#!/usr/bin/env bash
# Shared helpers for factory CLI scripts. Source this file; do not execute it.
# Callers are expected to set ROOT to the factory repository root first.

# Load KEY=VALUE pairs from the global factory env file without executing it.
# Values already present in the process environment take precedence.
factory_load_env() {
  local env_file="${FACTORY_ENV_FILE:-$ROOT/config/factory.env}"
  [[ -f "$env_file" ]] || return 0

  local line key value
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    [[ "$line" =~ ^[[:space:]]*$ ]] && continue
    [[ "$line" =~ ^[[:space:]]*# ]] && continue
    if [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
      key="${BASH_REMATCH[2]}"
      value="${BASH_REMATCH[3]}"
      while [[ "$value" == " "* ]]; do value="${value#?}"; done
      while [[ "$value" == *" " ]]; do value="${value%?}"; done
      if [[ "$value" =~ ^\"(.*)\"$ ]]; then
        value="${BASH_REMATCH[1]}"
      elif [[ "$value" =~ ^\'(.*)\'$ ]]; then
        value="${BASH_REMATCH[1]}"
      fi
      if [[ -z "${!key+x}" ]]; then
        export "$key=$value"
      fi
    fi
  done < "$env_file"
}

# bash-3.2-compatible case conversion (macOS ships bash 3.2 without ${var,,}).
factory_lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }
factory_upper() { printf '%s' "$1" | tr '[:lower:]' '[:upper:]'; }

# Resolve the Orca CLI command and export it as FACTORY_ORCA_CLI.
# Order: FACTORY_ORCA_CLI override, ORCA_CLI_COMMAND (set inside Orca
# sessions), orca-dev in Orca dev checkouts, then per platform: on Linux
# 'orca-ide' (never bare 'orca' outside an Orca terminal — that is the GNOME
# screen reader; 'orca' is only acceptable there when ORCA_TERMINAL_HANDLE is
# set), on macOS/other 'orca' with an 'orca-ide' fallback.
factory_resolve_orca_cli() {
  local candidate
  for candidate in "${FACTORY_ORCA_CLI:-}" "${ORCA_CLI_COMMAND:-}"; do
    [[ -n "$candidate" ]] || continue
    if command -v "$candidate" >/dev/null 2>&1; then
      export FACTORY_ORCA_CLI="$candidate"
      return 0
    fi
    echo "Orca CLI candidate '$candidate' is set but not executable or not on PATH." >&2
    return 127
  done
  if [[ -n "${ORCA_DEV_REPO_ROOT:-}" ]] && command -v orca-dev >/dev/null 2>&1; then
    export FACTORY_ORCA_CLI="orca-dev"
    return 0
  fi
  if [[ "$(uname -s)" == "Linux" ]]; then
    if command -v orca-ide >/dev/null 2>&1; then
      export FACTORY_ORCA_CLI="orca-ide"
      return 0
    fi
    if [[ -n "${ORCA_TERMINAL_HANDLE:-}" ]] && command -v orca >/dev/null 2>&1; then
      export FACTORY_ORCA_CLI="orca"
      return 0
    fi
  else
    if command -v orca >/dev/null 2>&1; then
      export FACTORY_ORCA_CLI="orca"
      return 0
    fi
    if command -v orca-ide >/dev/null 2>&1; then
      export FACTORY_ORCA_CLI="orca-ide"
      return 0
    fi
  fi
  cat >&2 <<'EOF'
Orca CLI not found. Tried: FACTORY_ORCA_CLI, ORCA_CLI_COMMAND, 'orca-ide' (Linux), 'orca' (macOS/other).
Fix: install Orca and its CLI (on macOS the command is 'orca'), run from an Orca
terminal, or set FACTORY_ORCA_CLI=/path/to/orca in config/factory.env.
EOF
  return 127
}

# Map a git remote URL to an SCM provider. On success echoes
# "<host>|<provider>|<path>" and returns 0; on failure returns 1 silently so
# candidate remotes can be probed without printing errors.
factory_map_remote_url() {
  local url="$1"
  if [[ "$url" =~ ^[^/@:]+@([^/:]+):(.+)$ ]]; then
    url="https://${BASH_REMATCH[1]}/${BASH_REMATCH[2]}"
  elif [[ "$url" =~ ^ssh://([^/@]+@)?([^/:]+)(:[0-9]+)?/(.+)$ ]]; then
    url="https://${BASH_REMATCH[2]}/${BASH_REMATCH[4]}"
  elif [[ "$url" =~ ^git://([^/:]+)/(.+)$ ]]; then
    url="https://${BASH_REMATCH[1]}/${BASH_REMATCH[2]}"
  elif [[ "$url" =~ ^https?://([^/@]+@)?([^/:]+)(:[0-9]+)?/(.+)$ ]]; then
    url="https://${BASH_REMATCH[2]}/${BASH_REMATCH[4]}"
  else
    return 1
  fi

  local host path
  host="${url#https://}"
  host="${host%%/*}"
  path="${url#https://$host/}"
  path="${path%/}"
  path="${path%.git}"
  path="${path%/}"

  [[ -n "$host" ]] || return 1
  if [[ ! "$path" =~ ^[A-Za-z0-9._~-]+(/[A-Za-z0-9._~-]+)+$ ]] || [[ "/$path/" == *"/../"* || "/$path/" == *"/./"* ]]; then
    return 1
  fi

  local github_host="${GITHUB_HOST:-github.com}"
  github_host="${github_host#*://}"
  github_host="${github_host%%/*}"
  github_host="${github_host%%:*}"

  local gitlab_raw="${GITLAB_BASE_URL:-https://gitlab.com}"
  gitlab_raw="${gitlab_raw#*://}"
  local gitlab_host="${gitlab_raw%%/*}"
  gitlab_host="${gitlab_host%%:*}"

  local provider=""
  if [[ "$(factory_lower "$host")" == "$(factory_lower "$github_host")" ]]; then
    provider="github"
  elif [[ "$(factory_lower "$host")" == "$(factory_lower "$gitlab_host")" ]]; then
    provider="gitlab"
  else
    return 1
  fi

  if [[ "$provider" == "github" ]]; then
    local -a parts
    IFS='/' read -ra parts <<< "$path"
    [[ ${#parts[@]} -eq 2 ]] || return 1
  fi

  printf '%s|%s|%s\n' "$host" "$provider" "$path"
}

# Print one line per configured remote: name, and its mapped host when it is a
# supported GitHub/GitLab URL or the raw URL marked unsupported.
factory_list_remotes() {
  local repo="$1" r rurl rmap
  local -a remotes
  remotes=($(git -C "$repo" remote 2>/dev/null))
  if [[ ${#remotes[@]} -eq 0 ]]; then
    echo "  (no remotes configured)"
    return 0
  fi
  for r in "${remotes[@]}"; do
    rurl="$(git -C "$repo" config --get "remote.$r.url" 2>/dev/null || true)"
    if [[ -n "$rurl" ]] && rmap="$(factory_map_remote_url "$rurl")"; then
      printf '  %s: %s (supported)\n' "$r" "${rmap%%|*}"
    else
      printf '  %s: %s (unsupported)\n' "$r" "${rurl:-<no url>}"
    fi
  done
}

# Choose the git remote of a working folder and derive SCM provider, host,
# namespace/repository path and a collision-safe run namespace.
# Args: <repo> [remote name from --remote]
# Remote selection order: --remote NAME > git config factory.remote >
# FACTORY_GIT_REMOTE (comma-separated preference list) > branch upstream >
# 'origin' > the only supported remote.
# Sets: SCM_REMOTE ORIGIN_URL SCM_PROVIDER SCM_HOST SCM_PATH SCM_WEB_URL SCM_REPO_ID
factory_resolve_origin() {
  local repo="$1"
  local cli_remote="${2:-}"
  [[ -d "$repo/.git" || -f "$repo/.git" ]] || { echo "Not a git repository: $repo" >&2; return 1; }

  local name="" url="" mapped="" source=""

  local explicit="$cli_remote"
  local explicit_source="--remote"
  if [[ -z "$explicit" ]]; then
    explicit="$(git -C "$repo" config --get factory.remote 2>/dev/null || true)"
    [[ -n "$explicit" ]] && explicit_source="git config factory.remote"
  fi

  if [[ -n "$explicit" ]]; then
    url="$(git -C "$repo" config --get "remote.$explicit.url" 2>/dev/null || true)"
    [[ -n "$url" ]] || { echo "Remote '$explicit' ($explicit_source) is not configured in $repo" >&2; return 1; }
    mapped="$(factory_map_remote_url "$url")" || {
      echo "Remote '$explicit' ($explicit_source) does not map to GitHub or GitLab: $url" >&2
      return 1
    }
    name="$explicit"
    source="$explicit_source"
  elif [[ -n "${FACTORY_GIT_REMOTE:-}" ]]; then
    local entry cand_url
    local -a entries
    IFS=',' read -ra entries <<< "$FACTORY_GIT_REMOTE"
    for entry in "${entries[@]}"; do
      entry="$(printf '%s' "$entry" | tr -d '[:space:]')"
      [[ -n "$entry" ]] || continue
      cand_url="$(git -C "$repo" config --get "remote.$entry.url" 2>/dev/null || true)"
      [[ -n "$cand_url" ]] || continue
      if mapped="$(factory_map_remote_url "$cand_url")"; then
        name="$entry"
        url="$cand_url"
        source="FACTORY_GIT_REMOTE"
        break
      fi
    done
    if [[ -z "$name" ]]; then
      echo "No remote from FACTORY_GIT_REMOTE ($FACTORY_GIT_REMOTE) exists in $repo and maps to GitHub or GitLab:" >&2
      factory_list_remotes "$repo" >&2
      return 1
    fi
  else
    local branch="" upstream="" uurl="" ourl=""
    branch="$(git -C "$repo" rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
    if [[ -n "$branch" && "$branch" != "HEAD" ]]; then
      upstream="$(git -C "$repo" config --get "branch.$branch.remote" 2>/dev/null || true)"
    fi
    if [[ -n "$upstream" ]]; then
      uurl="$(git -C "$repo" config --get "remote.$upstream.url" 2>/dev/null || true)"
      if [[ -n "$uurl" ]] && mapped="$(factory_map_remote_url "$uurl")"; then
        name="$upstream"
        url="$uurl"
        source="upstream of '$branch'"
      fi
    fi
    if [[ -z "$name" ]]; then
      ourl="$(git -C "$repo" config --get remote.origin.url 2>/dev/null || true)"
      if [[ -n "$ourl" ]] && mapped="$(factory_map_remote_url "$ourl")"; then
        name="origin"
        url="$ourl"
        source="origin"
      fi
    fi
    if [[ -z "$name" ]]; then
      local r rurl rmap count=0 cand="" cand_url="" cand_map=""
      for r in $(git -C "$repo" remote 2>/dev/null); do
        rurl="$(git -C "$repo" config --get "remote.$r.url" 2>/dev/null || true)"
        [[ -n "$rurl" ]] || continue
        if rmap="$(factory_map_remote_url "$rurl")"; then
          count=$((count + 1))
          cand="$r"
          cand_url="$rurl"
          cand_map="$rmap"
        fi
      done
      if [[ $count -eq 1 ]]; then
        name="$cand"
        url="$cand_url"
        mapped="$cand_map"
        source="only supported remote"
      else
        echo "Could not select a git remote in $repo: none or several configured remotes map to GitHub or GitLab." >&2
        factory_list_remotes "$repo" >&2
        echo "Pick one with --remote NAME, 'git -C $repo config factory.remote NAME', or FACTORY_GIT_REMOTE in config/factory.env." >&2
        return 1
      fi
    fi
  fi

  local scm_host scm_provider scm_path
  IFS='|' read -r scm_host scm_provider scm_path <<< "$mapped"

  SCM_REMOTE="$name"
  ORIGIN_URL="$url"
  SCM_PROVIDER="$scm_provider"
  SCM_HOST="$scm_host"
  SCM_PATH="$scm_path"
  SCM_WEB_URL="https://$scm_host/$scm_path"
  SCM_REPO_ID="$(factory_lower "$scm_host")__${scm_path//\//__}"

  if [[ "$name" != "origin" || "$source" != "origin" ]]; then
    echo "Using git remote '$name' ($SCM_WEB_URL) - $source" >&2
  fi
}

# Infer or validate the issue tracker and produce a canonical issue key.
# Args: <raw issue id> [jira|github]
# Sets: NORMALIZED_TRACKER ISSUE_KEY
factory_normalize_issue() {
  local raw="$1"
  local tracker="${2:-}"

  if [[ -z "$tracker" ]]; then
    if [[ "$raw" =~ ^#?[0-9]+$ ]]; then
      tracker="github"
    elif [[ "$raw" =~ ^[A-Za-z][A-Za-z0-9_]+-[0-9]+$ ]]; then
      tracker="jira"
    else
      echo "Cannot infer issue tracker from '$raw'. Use --tracker jira|github." >&2
      return 1
    fi
  fi

  case "$tracker" in
    github)
      if [[ ! "$raw" =~ ^#?([0-9]+)$ ]]; then
        echo "GitHub issue ID must be a number (optionally prefixed with #): $raw" >&2
        return 1
      fi
      NORMALIZED_TRACKER="github"
      ISSUE_KEY="${BASH_REMATCH[1]}"
      ;;
    jira)
      local upper
      upper="$(factory_upper "$raw")"
      if [[ ! "$upper" =~ ^[A-Z][A-Z0-9_]+-[0-9]+$ ]]; then
        echo "Jira issue ID must look like PROJ-123: $raw" >&2
        return 1
      fi
      NORMALIZED_TRACKER="jira"
      ISSUE_KEY="$upper"
      ;;
    *)
      echo "Unsupported issue tracker: $tracker (use jira or github)" >&2
      return 1
      ;;
  esac
}

# Resolve and validate the global notification provider.
# Prints: teams, google_chat, telegram, or empty when notifications are not configured.
factory_notification_provider() {
  local provider="${NOTIFICATION_PROVIDER:-}"
  if [[ -z "$provider" ]]; then
    local -a configured=()
    [[ -n "${TEAMS_WEBHOOK_URL:-}" ]] && configured+=("teams")
    [[ -n "${GOOGLE_CHAT_WEBHOOK_URL:-}" ]] && configured+=("google_chat")
    if [[ -n "${TELEGRAM_BOT_TOKEN:-}" || -n "${TELEGRAM_CHAT_ID:-}" ]]; then
      configured+=("telegram")
    fi
    if [[ ${#configured[@]} -gt 1 ]]; then
      echo "Multiple notification channels configured (${configured[*]}); set NOTIFICATION_PROVIDER." >&2
      return 1
    elif [[ ${#configured[@]} -eq 1 ]]; then
      provider="${configured[0]}"
    fi
  fi

  if [[ -n "$provider" ]]; then
    case "$provider" in
      teams)
        [[ -n "${TEAMS_WEBHOOK_URL:-}" ]] || { echo "NOTIFICATION_PROVIDER=teams requires TEAMS_WEBHOOK_URL" >&2; return 1; }
        ;;
      google_chat)
        [[ -n "${GOOGLE_CHAT_WEBHOOK_URL:-}" ]] || { echo "NOTIFICATION_PROVIDER=google_chat requires GOOGLE_CHAT_WEBHOOK_URL" >&2; return 1; }
        ;;
      telegram)
        [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]] || {
          echo "NOTIFICATION_PROVIDER=telegram requires TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID" >&2
          return 1
        }
        ;;
      *)
        echo "Unsupported NOTIFICATION_PROVIDER: $provider (use teams, google_chat or telegram)" >&2
        return 1
        ;;
    esac
  fi

  printf '%s' "$provider"
}

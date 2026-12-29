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

# Resolve the git 'origin' remote of a working folder and derive SCM provider,
# host, namespace/repository path and a collision-safe run namespace.
# Sets: ORIGIN_URL SCM_PROVIDER SCM_HOST SCM_PATH SCM_WEB_URL SCM_REPO_ID
factory_resolve_origin() {
  local repo="$1"
  [[ -d "$repo/.git" || -f "$repo/.git" ]] || { echo "Not a git repository: $repo" >&2; return 1; }

  local origin
  # Read the configured URL rather than `remote get-url`: URL rewriting such as
  # url.<mirror>.insteadOf would otherwise hide the logical provider host/repo.
  origin="$(git -C "$repo" config --get remote.origin.url 2>/dev/null)" || {
    echo "No 'origin' remote configured in $repo" >&2
    return 1
  }

  local url="$origin"
  if [[ "$url" =~ ^[^/@:]+@([^/:]+):(.+)$ ]]; then
    url="https://${BASH_REMATCH[1]}/${BASH_REMATCH[2]}"
  elif [[ "$url" =~ ^ssh://([^/@]+@)?([^/:]+)(:[0-9]+)?/(.+)$ ]]; then
    url="https://${BASH_REMATCH[2]}/${BASH_REMATCH[4]}"
  elif [[ "$url" =~ ^git://([^/:]+)/(.+)$ ]]; then
    url="https://${BASH_REMATCH[1]}/${BASH_REMATCH[2]}"
  elif [[ "$url" =~ ^https?://([^/@]+@)?([^/:]+)(:[0-9]+)?/(.+)$ ]]; then
    url="https://${BASH_REMATCH[2]}/${BASH_REMATCH[4]}"
  else
    echo "Unsupported origin URL: $origin" >&2
    return 1
  fi

  local host path
  host="${url#https://}"
  host="${host%%/*}"
  path="${url#https://$host/}"
  path="${path%/}"
  path="${path%.git}"
  path="${path%/}"

  [[ -n "$host" ]] || { echo "Could not parse host from origin: $origin" >&2; return 1; }
  if [[ ! "$path" =~ ^[A-Za-z0-9._~-]+(/[A-Za-z0-9._~-]+)+$ ]] || [[ "/$path/" == *"/../"* || "/$path/" == *"/./"* ]]; then
    echo "Unsupported repository path in origin URL: $origin" >&2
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
  if [[ "${host,,}" == "${github_host,,}" ]]; then
    provider="github"
  elif [[ "${host,,}" == "${gitlab_host,,}" ]]; then
    provider="gitlab"
  else
    echo "Cannot map origin host '$host' to GitHub or GitLab (GITHUB_HOST=${github_host}, GITLAB_BASE_URL=${GITLAB_BASE_URL:-https://gitlab.com})" >&2
    return 1
  fi

  local -a parts
  IFS='/' read -ra parts <<< "$path"
  if [[ "$provider" == "github" && ${#parts[@]} -ne 2 ]]; then
    echo "GitHub origin must point to owner/repo: $origin" >&2
    return 1
  fi

  ORIGIN_URL="$origin"
  SCM_PROVIDER="$provider"
  SCM_HOST="$host"
  SCM_PATH="$path"
  SCM_WEB_URL="https://$host/$path"
  SCM_REPO_ID="${host,,}__${path//\//__}"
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
      local upper="${raw^^}"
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

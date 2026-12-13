#!/usr/bin/env bash
# Ephemeral Git worktree and deterministic session wrapper for Agent Factory jobs.
set -euo pipefail

# Sanitize inherited git state: when invoked from a git hook, git exports
# vars like a relative GIT_INDEX_FILE that break git commands run from
# other working directories (mirrors/worktrees).
unset GIT_INDEX_FILE GIT_DIR GIT_WORK_TREE GIT_QUARANTINE_PATH \
    GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE

WORKTREE_BASE_DIR="${WORKTREE_BASE_DIR:-/var/lib/agent-factory}"
MIRROR_DIR="${WORKTREE_BASE_DIR}/mirrors"
WORKTREE_DIR="${WORKTREE_BASE_DIR}/worktrees"
BASE_BRANCH="${AGENT_BASE_BRANCH:-main}"

usage() {
  cat <<'EOF'
Usage: agent_worktree.sh <command> [options]

Commands:
  session-id --repo <slug> --issue <num> [--stage <stage>]
      Print deterministic 16-char hex session ID.

  create --repo <slug> --repo-url <url> --issue <num> [--stage <stage>]
      Sync bare mirror, create isolated worktree, and write .agent_session.json.

  status --repo <slug> --issue <num> [--stage <stage>]
      Print worktree path and .agent_session.json if present.

  cleanup --repo <slug> --issue <num> [--stage <stage>]
      Remove the isolated worktree, delete the local agent branch, and prune.
EOF
}

compute_session_id() {
  local repo="$1"
  local issue="$2"
  local stage="$3"
  printf '%s:issue-%s:%s' "$repo" "$issue" "$stage" | sha256sum | awk '{print substr($1, 1, 16)}'
}

sanitize_name() {
  printf '%s' "$1" | tr '/:' '--' | tr -cd 'a-zA-Z0-9._-'
}

parse_args() {
  REPO=""
  REPO_URL=""
  ISSUE=""
  STAGE="implement"

  while [ "$#" -gt 0 ]; do
    case "$1" in
      --repo)
        REPO="${2:-}"
        shift 2
        ;;
      --repo-url)
        REPO_URL="${2:-}"
        shift 2
        ;;
      --issue)
        ISSUE="${2:-}"
        shift 2
        ;;
      --stage)
        STAGE="${2:-}"
        shift 2
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        echo "Unknown argument: $1" >&2
        usage >&2
        exit 1
        ;;
    esac
  done

  if [ -z "$REPO" ] || [ -z "$ISSUE" ]; then
    echo "Error: --repo and --issue are required." >&2
    exit 1
  fi
}

cmd_session_id() {
  parse_args "$@"
  compute_session_id "$REPO" "$ISSUE" "$STAGE"
}

cmd_create() {
  parse_args "$@"
  if [ -z "$REPO_URL" ]; then
    echo "Error: --repo-url is required for create." >&2
    exit 1
  fi

  local safe_repo session_id slug mirror_path wt_path branch_name
  safe_repo="$(sanitize_name "$REPO")"
  session_id="$(compute_session_id "$REPO" "$ISSUE" "$STAGE")"
  slug="${safe_repo}-issue-${ISSUE}-${STAGE}"
  mirror_path="${MIRROR_DIR}/${safe_repo}.git"
  wt_path="${WORKTREE_DIR}/${slug}"
  branch_name="agent/${slug}"

  mkdir -p "$MIRROR_DIR" "$WORKTREE_DIR"

  if [ ! -d "$mirror_path" ]; then
    git clone --bare "$REPO_URL" "$mirror_path" >&2
  else
    git -C "$mirror_path" fetch --prune origin "+refs/heads/*:refs/heads/*" >&2
  fi

  if [ -d "$wt_path" ]; then
    echo "$wt_path"
    return 0
  fi

  if git -C "$mirror_path" show-ref --verify --quiet "refs/heads/${branch_name}"; then
    git -C "$mirror_path" worktree add "$wt_path" "$branch_name" >&2
  else
    git -C "$mirror_path" worktree add -b "$branch_name" "$wt_path" "$BASE_BRANCH" >&2
  fi

  local exclude_file="${mirror_path}/info/exclude"
  mkdir -p "$(dirname "$exclude_file")"
  if ! grep -qxF ".agent_session.json" "$exclude_file" 2>/dev/null; then
    echo ".agent_session.json" >> "$exclude_file"
  fi

  cat > "${wt_path}/.agent_session.json" <<EOF
{
  "session_id": "${session_id}",
  "repo": "${REPO}",
  "issue_number": ${ISSUE},
  "stage": "${STAGE}",
  "branch": "${branch_name}",
  "worktree_path": "${wt_path}"
}
EOF

  echo "$wt_path"
}

cmd_status() {
  parse_args "$@"
  local safe_repo slug wt_path
  safe_repo="$(sanitize_name "$REPO")"
  slug="${safe_repo}-issue-${ISSUE}-${STAGE}"
  wt_path="${WORKTREE_DIR}/${slug}"

  if [ ! -d "$wt_path" ]; then
    echo "Worktree not found: $wt_path" >&2
    exit 1
  fi

  cat "${wt_path}/.agent_session.json"
}

cmd_cleanup() {
  parse_args "$@"
  local safe_repo slug mirror_path wt_path branch_name
  safe_repo="$(sanitize_name "$REPO")"
  slug="${safe_repo}-issue-${ISSUE}-${STAGE}"
  mirror_path="${MIRROR_DIR}/${safe_repo}.git"
  wt_path="${WORKTREE_DIR}/${slug}"
  branch_name="agent/${slug}"

  if [ -d "$mirror_path" ]; then
    if [ -d "$wt_path" ]; then
      git -C "$mirror_path" worktree remove --force "$wt_path" >&2
    fi
    git -C "$mirror_path" worktree prune >&2
    if git -C "$mirror_path" show-ref --verify --quiet "refs/heads/${branch_name}"; then
      git -C "$mirror_path" branch -D "$branch_name" >&2
    fi
  fi
}

main() {
  if [ "$#" -lt 1 ]; then
    usage >&2
    exit 1
  fi

  local cmd="$1"
  shift

  case "$cmd" in
    session-id) cmd_session_id "$@" ;;
    create)     cmd_create "$@" ;;
    status)     cmd_status "$@" ;;
    cleanup)    cmd_cleanup "$@" ;;
    -h|--help)  usage; exit 0 ;;
    *)
      echo "Unknown command: $cmd" >&2
      usage >&2
      exit 1
      ;;
  esac
}

main "$@"

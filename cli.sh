#!/bin/bash
# Keep setup local to the invocation; sourcing this file must never exit the caller.
_cedarcli_source() {
  # zsh, the default macOS shell, has no BASH_SOURCE. Its %x names the file being sourced. The eval
  # keeps bash from meeting that expansion.
  if [ -n "${ZSH_VERSION:-}" ]; then
    eval 'printf "%s" "${(%):-%x}"'
  else
    printf '%s' "${BASH_SOURCE[0]}"
  fi
}
_cedarcli_run() {
  local cedar_cli_cwd="$PWD" cedar_cli_rc next_git_path cedar_home_inferred cedar_cli_source
  local NEXT_GIT_FILE=$HOME/.cedar/next_git_repo
  if [ -z "${CEDAR_HOME:-}" ]; then
    echo 'CEDAR_HOME must name the CEDAR installation directory; cedarcli reads nothing else' >&2
    echo 'to find the estate, and resolves the mode and profile itself once it has this.' >&2
    # This script lives at $CEDAR_HOME/cedar-cli/cli.sh, so its own location names the answer.
    cedar_cli_source=$(_cedarcli_source)
    if [ -n "$cedar_cli_source" ]; then
      cedar_home_inferred=$(cd "$(dirname "$cedar_cli_source")/.." 2>/dev/null && pwd)
    fi
    if [ -n "${cedar_home_inferred:-}" ]; then
      echo 'This copy is installed under one, so export that:' >&2
      echo "    export CEDAR_HOME=$cedar_home_inferred" >&2
    fi
    return 1
  fi
  if (
    cd "$CEDAR_HOME/cedar-cli" || exit 1
    # The CLI runs from its own checkout, so a path the caller typed is resolved against this.
    export CEDAR_CLI_CALLER_DIR="$cedar_cli_cwd"
    # Checked before activating: activate is a plain shell script and still sources cleanly after
    # the interpreter it was built against has been upgraded away, so sourcing first turns a
    # recoverable environment into a silent exit.
    if [ ! -x .venv/bin/python3 ]; then
      if [ -d .venv ]; then
        echo "The Python in $CEDAR_HOME/cedar-cli/.venv is gone; an interpreter upgrade leaves" >&2
        echo "its python3 link pointing at nothing. Rebuild the environment:" >&2
      else
        echo "There is no Python environment at $CEDAR_HOME/cedar-cli/.venv. Create it:" >&2
      fi
      echo "    cd $CEDAR_HOME/cedar-cli" >&2
      echo "    rm -rf .venv && python3 -m venv .venv" >&2
      echo "    .venv/bin/python3 -m pip install --require-hashes -r requirements.lock" >&2
      exit 1
    fi
    if ! source .venv/bin/activate; then
      echo "$CEDAR_HOME/cedar-cli/.venv/bin/activate could not be sourced; rebuild the" >&2
      echo "environment with the three commands in the cedar-cli README." >&2
      exit 1
    fi
    .venv/bin/python3 "$CEDAR_HOME/cedar-cli/cedar.py" "$@"
  ); then
    cedar_cli_rc=0
  else
    cedar_cli_rc=$?
  fi
  if [ "$cedar_cli_rc" -eq 0 ] && [ -f "$NEXT_GIT_FILE" ]; then
    next_git_path=$(cat "$NEXT_GIT_FILE") || return 1
    # The record is used once. Removing it first keeps a repository that has since been moved or
    # deleted from failing every later command.
    rm "$NEXT_GIT_FILE" || return 1
    cd "$next_git_path" || return 1
  fi
  return "$cedar_cli_rc"
}
_cedarcli_run "$@"

#!/usr/bin/env bash
# Print a gazette brief and open it in the browser. Meant for a scheduler such as Hermes
# cron (as a no-agent script job) or a systemd user timer:
#
#   gazette-brief.sh EDITION
#
# stdout is a one-line notice plus the HTML path (Hermes delivers it as the job's message);
# on failure it is the tail of the output, and the exit status is non-zero.
# Environment: GAZETTE_REPO (default: the checkout this script lives in), GAZETTE_HOME
# (passed through to gazette), GAZETTE_NO_OPEN=1 to skip opening the browser.
set -uo pipefail
opened=yes

edition="${1:?usage: gazette-brief.sh EDITION}"
here="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
repo="${GAZETTE_REPO:-$(cd "$here/../.." && pwd)}"

if [ -x "$repo/.venv/bin/gazette" ]; then
  gazette=("$repo/.venv/bin/gazette")
else
  gazette=(uv run --quiet --project "$repo" gazette)
fi

out="$(cd "$repo" && "${gazette[@]}" brief "$edition" 2>&1)"
status=$?
html="$(printf '%s\n' "$out" | grep -E '^/.*\.html$' | tail -1)"

if [ "$status" -ne 0 ] || [ -z "$html" ]; then
  echo "The $edition gazette failed (exit $status):"
  printf '%s\n' "$out" | grep -v -i socks | tail -8
  exit 1
fi

if [ "${GAZETTE_NO_OPEN:-0}" != "1" ]; then
  uri="file://$html"
  # Launch the browser as its own unit, not as a child of the scheduler: a restarting
  # scheduler service would otherwise take a freshly started browser down with it.
  if command -v uwsm >/dev/null 2>&1; then
    uwsm app -- xdg-open "$uri" >/dev/null 2>&1 || opened=no
  elif command -v systemd-run >/dev/null 2>&1; then
    systemd-run --user --collect --quiet xdg-open "$uri" >/dev/null 2>&1 || opened=no
  else
    setsid -f xdg-open "$uri" >/dev/null 2>&1 || opened=no
  fi
fi

headline="$(printf '%s\n' "$out" | grep -E '\[[^]]*citations\]$' | tail -1 | sed 's/  \[.*//')"
echo "The $edition gazette is out: ${headline:-(no headline)}"
[ "${opened:-yes}" = no ] && echo "(could not open it in the browser)"
echo "$html"

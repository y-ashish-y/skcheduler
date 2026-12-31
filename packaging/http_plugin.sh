#!/bin/sh
# skcheduler built-in HTTP Request plugin.
# Parameters arrive as upper-case environment variables (Cronicle plugin convention):
# METHOD, URL, HEADERS, DATA, TIMEOUT, FOLLOW_REDIRECTS, SUCCESS_MATCH, ERROR_MATCH.
set -u
url="${URL:-}"
if [ -z "$url" ]; then
  echo "HTTP plugin: URL parameter is required" >&2
  exit 1
fi
method=$(printf '%s' "${METHOD:-GET}" | tr '[:lower:]' '[:upper:]')
timeout="${TIMEOUT:-30}"
[ -n "$timeout" ] || timeout=30
body=$(mktemp "${TMPDIR:-/tmp}/skhttp-body.XXXXXX") || exit 1
hdrs=$(mktemp "${TMPDIR:-/tmp}/skhttp-hdrs.XXXXXX") || { rm -f "$body"; exit 1; }
cleanup() { rm -f "$body" "$hdrs"; }
trap cleanup EXIT

set -- -sS -o "$body" -D "$hdrs" -X "$method" --max-time "$timeout" --connect-timeout "$timeout" -w '%{http_code}'
case "$(printf '%s' "${FOLLOW_REDIRECTS:-false}" | tr '[:upper:]' '[:lower:]')" in
  true|1|yes|on) set -- "$@" -L --max-redirs 32 ;;
esac
if [ -n "${HEADERS:-}" ]; then
  oldifs=$IFS
  IFS='
'
  set -f
  for line in ${HEADERS}; do
    IFS=$oldifs
    [ -n "$line" ] && set -- "$@" -H "$line"
    IFS='
'
  done
  set +f
  IFS=$oldifs
fi
if [ "$method" = "POST" ] || [ "$method" = "PUT" ] || [ "$method" = "PATCH" ]; then
  set -- "$@" --data-binary "${DATA:-}"
fi
set -- "$@" "$url"
code=$(curl "$@")
rc=$?
if [ "$rc" -ne 0 ]; then
  [ -f "$hdrs" ] && cat "$hdrs"
  [ -f "$body" ] && cat "$body"
  echo "HTTP plugin: request failed (curl exit $rc)" >&2
  exit "$rc"
fi
cat "$hdrs" "$body"
case "$code" in
  [45][0-9][0-9])
    echo "HTTP plugin: server returned HTTP $code" >&2
    exit 1
    ;;
esac
if [ -n "${SUCCESS_MATCH:-}" ] && ! grep -Eq -- "$SUCCESS_MATCH" "$body"; then
  echo "HTTP plugin: response did not match SUCCESS_MATCH" >&2
  exit 1
fi
if [ -n "${ERROR_MATCH:-}" ] && grep -Eq -- "$ERROR_MATCH" "$body"; then
  echo "HTTP plugin: response matched ERROR_MATCH" >&2
  exit 1
fi
exit 0

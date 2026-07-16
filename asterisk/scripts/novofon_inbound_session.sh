#!/bin/sh
# Create a Novofon inbound call session before Asterisk answers the call.
# stdout is deliberately a tiny JSON gate result; the full plugin response can
# contain a multi-kilobyte briefing and must never cross an Asterisk variable.
# Every error is fail-closed.
set -eu

CONTROL_URL="${NOVOFON_CONTROL_URL:-http://127.0.0.1:18776/voice/inbound-session}"
CURL_CONFIG="${NOVOFON_CONTROL_CURL_CONFIG:-/var/lib/asterisk/voice/novofon/control.curlrc}"

if [ "$#" -ne 3 ]; then
    printf 'usage: %s <call-uuid> <caller> <called>\n' "$0" >&2
    exit 64
fi

CALL_ID=$1
CALLER=$(printf '%s' "$2" | tr -cd '0-9+')
CALLED=$(printf '%s' "$3" | tr -cd '0-9+')
UUID_RE='^[0-9A-Fa-f]\{8\}-[0-9A-Fa-f]\{4\}-[0-9A-Fa-f]\{4\}-[0-9A-Fa-f]\{4\}-[0-9A-Fa-f]\{12\}$'

if ! expr "$CALL_ID" : "$UUID_RE" >/dev/null 2>&1; then
    printf 'invalid call UUID\n' >&2
    exit 65
fi
if [ -z "$CALLER" ] || [ -z "$CALLED" ]; then
    printf 'caller or called number is empty after sanitization\n' >&2
    exit 66
fi
if [ ! -r "$CURL_CONFIG" ]; then
    printf 'control curl config is missing or unreadable: %s\n' "$CURL_CONFIG" >&2
    exit 67
fi

JSON=$(printf '{"callId":"%s","caller":"%s","from":"%s","to":"%s"}' \
    "$CALL_ID" "$CALLER" "$CALLER" "$CALLED")

if ! BODY=$(curl --config "$CURL_CONFIG" --fail --silent --show-error \
    --connect-timeout 1.5 --max-time 3 \
    --header 'Content-Type: application/json' \
    --request POST --data "$JSON" "$CONTROL_URL"); then
    printf 'inbound control request failed\n' >&2
    exit 68
fi

case "$BODY" in
    *'"ok":true'*) printf '%s' '{"ok":true}' ;;
    *) printf 'inbound control returned an invalid response\n' >&2; exit 69 ;;
esac

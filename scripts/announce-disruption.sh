#!/usr/bin/env bash
#
# Announce a planned Unraid disruption (reboot, array stop, Docker stop/restart,
# anything that interrupts other containers) to Discord and to Unraid's own
# notifications, so planned downtime is never mistaken for an outage.
#
# Usage (on the Unraid server, as root):
#   bash /boot/config/scripts/announce-disruption.sh start <who> <what> [minutes]
#   bash /boot/config/scripts/announce-disruption.sh done  <who> <what>
#
#   <who>      the project or person acting, e.g. "dk-predictions #7"
#   <what>     the action, e.g. "reboot test"
#   [minutes]  expected length of the disruption (start only)
#
# Output: one status line per channel, "discord: sent" / "discord: not sent (<reason>)"
# and "notify: sent" / "notify: not sent (<reason>)". Every call also writes one
# syslog line tagged announce-disruption.
#
# Exit: 0 at least one channel delivered, 1 none delivered, 2 bad arguments.
#
# The Discord webhook URL is read from ANNOUNCE_WEBHOOK_FILE and handed to curl on
# stdin, so it never appears in argv, output or logs. When the array is stopped
# that file is unavailable and only the Unraid notification goes out.
#
# Environment (defaults suit the server; tests override them):
#   ANNOUNCE_WEBHOOK_FILE  /mnt/user/appdata/server-announce/discord-webhook
#   ANNOUNCE_NOTIFY        /usr/local/emhttp/webGui/scripts/notify
#   ANNOUNCE_CURL          curl
#   ANNOUNCE_LOGGER        logger
#   ANNOUNCE_HOST          the short hostname

set -u

WEBHOOK_FILE="${ANNOUNCE_WEBHOOK_FILE:-/mnt/user/appdata/server-announce/discord-webhook}"
NOTIFY="${ANNOUNCE_NOTIFY:-/usr/local/emhttp/webGui/scripts/notify}"
CURL="${ANNOUNCE_CURL:-curl}"
LOGGER="${ANNOUNCE_LOGGER:-logger}"
HOST="${ANNOUNCE_HOST:-$(hostname -s 2>/dev/null || hostname)}"

usage() {
    echo "usage: ${0##*/} start <who> <what> [minutes] | done <who> <what>" >&2
    exit 2
}

clean() {   # one line, no control characters, at most 200 characters
    printf '%s' "$1" | tr -d '\000-\037\177' | cut -c1-200
}

json_string() {
    local s
    s=$(printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g')
    printf '"%s"' "$s"
}

with_timeout() {
    if command -v timeout >/dev/null 2>&1; then timeout 20 "$@"; else "$@"; fi
}

[ $# -ge 3 ] || usage
mode=$1
who=$(clean "$2")
what=$(clean "$3")
minutes=${4:-}
[ -n "$who" ] && [ -n "$what" ] || usage
case "$mode" in
    start)
        [ $# -le 4 ] || usage
        case "$minutes" in ''|*[!0-9]*) [ -z "$minutes" ] || usage ;; esac
        ;;
    done) [ $# -eq 3 ] || usage ;;
    *) usage ;;
esac

stamp=$(date '+%H:%M %Z')
if [ "$mode" = start ]; then
    expect=""
    [ -n "$minutes" ] && expect=" (expect ~${minutes} min)"
    subject="Planned disruption starting: $what"
    text=":warning: **$HOST**: $who is starting: $what$expect. $stamp"
    level=warning
else
    subject="Planned disruption finished: $what"
    text=":white_check_mark: **$HOST**: $who finished: $what. $stamp"
    level=normal
fi

"$LOGGER" -t announce-disruption "$mode who=$who what=$what${minutes:+ minutes=$minutes}" 2>/dev/null

delivered=0

if [ ! -r "$WEBHOOK_FILE" ]; then
    echo "discord: not sent (no webhook at $WEBHOOK_FILE)"
else
    url=$(tr -d '\r\n' <"$WEBHOOK_FILE")
    if ! printf '%s' "$url" | grep -Eq '^https://(discord|discordapp)\.com/api/webhooks/[0-9]+/[A-Za-z0-9_-]+$'; then
        echo "discord: not sent (webhook file is not a Discord webhook URL)"
    else
        body="{\"content\":$(json_string "$text"),\"username\":\"Unraid\",\"allowed_mentions\":{\"parse\":[]}}"
        code=$(printf 'url = "%s"\n' "$url" | "$CURL" -q -sS -m 20 -o /dev/null -w '%{http_code}' \
            -H 'Content-Type: application/json' --data-binary "$body" -K - 2>/dev/null)
        case "$code" in
            2??) echo "discord: sent"; delivered=1 ;;
            ''|000) echo "discord: not sent (no answer from Discord)" ;;
            *) echo "discord: not sent (HTTP $code)" ;;
        esac
    fi
fi

if [ ! -x "$NOTIFY" ]; then
    echo "notify: not sent (no notify at $NOTIFY)"
elif with_timeout "$NOTIFY" -e unraid-disruption -s "$subject" -d "$who: $what$([ "$mode" = start ] && printf '%s' "${expect:-}")" -i "$level" >/dev/null 2>&1; then
    echo "notify: sent"
    delivered=1
else
    echo "notify: not sent (notify failed or took over 20 s)"
fi

[ "$delivered" -eq 1 ] && exit 0
exit 1

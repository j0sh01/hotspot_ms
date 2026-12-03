#!/bin/sh
# Sandboxed tests for hotspot_agent.sh - specifically the openNDS watchdog.
#
# ndsctl / wget / jsonfilter / logger are stubbed and the openNDS init script is
# replaced, so a portal that starts dead and then recovers can be simulated
# without a router.
#
# Usage: sh tests/test_hotspot_agent.sh

set -u

APP_ROOT=$(cd "$(dirname "$0")/.." && pwd)
WORK="${TMPDIR:-/tmp}/hotspot-agent-tests.$$"
STUB="$WORK/bin"
mkdir -p "$STUB"
trap 'rm -rf "$WORK"' EXIT INT TERM

FAILED=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s: %s\n' "$1" "$2"; FAILED=$((FAILED + 1)); }

# ---------------------------------------------------------------- stubs -----
cat >"$STUB/ndsctl" <<'STUB'
#!/bin/sh
# NDS_DEAD=1 looks like a daemon that is not running; otherwise it answers the
# way a healthy openNDS with no clients does.
if [ "${NDS_DEAD:-0}" = "1" ]; then
  exit 1
fi
[ "$1" = "json" ] && printf '%s\n' '{}'
exit 0
STUB

cat >"$STUB/wget" <<'STUB'
#!/bin/sh
exit 0
STUB

cat >"$STUB/jsonfilter" <<'STUB'
#!/bin/sh
exit 0
STUB

cat >"$STUB/logger" <<'STUB'
#!/bin/sh
printf '%s\n' "$*" >>"$LOGGER_LOG"
STUB

cat >"$WORK/opennds-init" <<'STUB'
#!/bin/sh
printf 'restart %s\n' "$*" >>"$OPENNDS_LOG"
exit 0
STUB

chmod +x "$STUB"/* "$WORK/opennds-init"

export PATH="$STUB:$PATH"
export HOTSPOT_CONF="$WORK/hotspot.conf"
export HOTSPOT_NDS_MISS_FILE="$WORK/misses"
export HOTSPOT_NDS_RESTART_FILE="$WORK/restarted"
export OPENNDS_INIT="$WORK/opennds-init"
export LOGGER_LOG="$WORK/logger.log"
export OPENNDS_LOG="$WORK/opennds.log"
: >"$LOGGER_LOG"
: >"$OPENNDS_LOG"

cat >"$HOTSPOT_CONF" <<CONF
PORTAL_URL='https://portal.example.com'
NAS_IDENTIFIER='Kili Kitonga'
NAS_SECRET='secret'
POLL_INTERVAL='20'
CONF

run_once() { sh "$APP_ROOT/hotspot_ms/scripts/hotspot_agent.sh" --once >/dev/null 2>&1; }
dead_cycle() { ( export NDS_DEAD=1; run_once ); }
restarts() { grep -c restart "$OPENNDS_LOG" 2>/dev/null; }

# --------------------------------------------------------------- tests ------
# A daemon that is still binding its socket is normal; one or two silent cycles
# must not cause a restart.
dead_cycle
dead_cycle
if [ "$(restarts)" -eq 0 ]; then
    pass "two silent cycles do not restart openNDS"
else
    fail "two silent cycles do not restart openNDS" "$(cat "$OPENNDS_LOG")"
fi

# Three silent cycles is a dead portal.
dead_cycle
if [ "$(restarts)" -eq 1 ]; then
    pass "a dead portal restarts openNDS"
else
    fail "a dead portal restarts openNDS" "$(cat "$OPENNDS_LOG")"
fi

# Never thrash: further misses inside five minutes are left to the daemon.
dead_cycle
dead_cycle
dead_cycle
if [ "$(restarts)" -eq 1 ]; then
    pass "restarts are rate limited"
else
    fail "restarts are rate limited" "$(cat "$OPENNDS_LOG")"
fi

# A healthy cycle clears the miss counter, so a later outage needs three fresh
# silent cycles rather than restarting on the first one.
( export NDS_DEAD=0; run_once )
if [ "$(cat "$HOTSPOT_NDS_MISS_FILE" 2>/dev/null)" = "0" ]; then
    pass "a healthy cycle resets the miss counter"
else
    fail "a healthy cycle resets the miss counter" \
        "misses=$(cat "$HOTSPOT_NDS_MISS_FILE" 2>/dev/null)"
fi

printf '\n'
if [ "$FAILED" -eq 0 ]; then
    echo "all agent tests passed"
    exit 0
fi
echo "$FAILED agent test(s) failed"
exit 1

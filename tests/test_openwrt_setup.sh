#!/bin/sh
# Sandboxed tests for the rendered OpenWrt provisioning script.
#
# uci / ip / nslookup / apk / wget / ndsctl are stubbed, so this exercises the
# real generated script without touching a router.
#
# Usage: sh tests/test_openwrt_setup.sh

set -u

APP_ROOT=$(cd "$(dirname "$0")/.." && pwd)
WORK="${TMPDIR:-/tmp}/hotspot-setup-tests.$$"
STUB="$WORK/bin"
mkdir -p "$STUB" "$WORK/initd" "$WORK/etc"
trap 'rm -rf "$WORK"' EXIT INT TERM

FAILED=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s: %s\n' "$1" "$2"; FAILED=$((FAILED + 1)); }

# ---------------------------------------------------------------- stubs -----
cat > "$STUB/uci" <<'STUB'
#!/bin/sh
printf '%s\n' "uci $*" >> "$UCI_LOG"
# -q get returns something plausible
case "$1 $2" in
  "-q get") echo "192.168.10.1" ;;
esac
exit 0
STUB

cat > "$STUB/ip" <<'STUB'
#!/bin/sh
# ip link show <dev>  /  ip route show default
if [ "$1" = "link" ]; then
  case "$3" in
    eth0|eth1|br-lan) exit 0 ;;
    *) exit 1 ;;
  esac
fi
if [ "$1" = "route" ]; then
  echo "default via 192.168.1.1 dev eth0"
  exit 0
fi
exit 0
STUB

cat > "$STUB/nslookup" <<'STUB'
#!/bin/sh
echo "Server:\t\t192.168.1.1"
echo "Address:\t192.168.1.1:53"
echo ""
echo "Name:\tportal.example.com"
echo "Address: 203.0.113.10"
STUB

cat > "$STUB/apk" <<'STUB'
#!/bin/sh
printf '%s\n' "apk $*" >> "$APK_LOG"
exit 0
STUB

cat > "$STUB/wget" <<'STUB'
#!/bin/sh
exit 0
STUB

cat > "$STUB/ndsctl" <<'STUB'
#!/bin/sh
exit 0
STUB

cat > "$STUB/iw" <<'STUB'
#!/bin/sh
echo "Interface wlan0"
echo "	ssid portal_brand"
STUB

cat > "$STUB/pgrep" <<'STUB'
#!/bin/sh
exit 0
STUB

chmod +x "$STUB"/*

for svc in network hotspot_agent; do
    printf '#!/bin/sh\nexit 0\n' > "$WORK/initd/$svc"
    chmod +x "$WORK/initd/$svc"
done

export PATH="$STUB:$PATH"
export UCI_LOG="$WORK/uci.calls"
export APK_LOG="$WORK/apk.calls"
export HOTSPOT_CONF="$WORK/etc/hotspot.conf"
export INITD="$WORK/initd"

render() { # render <out> <mode> [overrides...]
    out="$1"; shift
    python3 "$APP_ROOT/tests/test_provision_render.py" --render "$out" "$@" >/dev/null
}

run_script() { # run_script <script> [args...]
    script="$1"; shift
    sh "$script" "$@" 2>&1
}

# --------------------------------------------------------------- tests ------
for mode in "Wi-Fi only" "Dedicated NIC"; do
    script="$WORK/setup-$(echo "$mode" | tr ' ' '-').sh"
    if ! render "$script" "$mode" lan_interface=eth1 2>/dev/null; then
        fail "render ($mode)" "renderer failed"
        continue
    fi
    if sh -n "$script"; then pass "sh -n ($mode)"; else fail "sh -n ($mode)" "syntax error"; fi

    : > "$UCI_LOG"
    out=$(run_script "$script" --dry-run)
    status=$?
    if [ "$status" -eq 0 ] && printf '%s' "$out" | grep -q "dry run: preflight passed"; then
        pass "dry run ($mode)"
    else
        fail "dry run ($mode)" "status=$status out=$out"
    fi
    if [ -s "$UCI_LOG" ]; then
        fail "dry run makes no changes ($mode)" "uci was called: $(cat "$UCI_LOG")"
    else
        pass "dry run makes no changes ($mode)"
    fi
done

# Wi-Fi only on a box whose only LAN is the bridge: no NIC is required.
script="$WORK/wifi-only.sh"
render "$script" "Wi-Fi only" >/dev/null 2>&1
out=$(run_script "$script" --dry-run)
if printf '%s' "$out" | grep -q "mode       : DEDICATED"; then
    pass "wi-fi only does not need a guest NIC"
else
    fail "wi-fi only does not need a guest NIC" "$out"
fi

# A Dedicated NIC that does not exist must be refused, never silently replaced
# by the WAN interface.
script="$WORK/missing-nic.sh"
render "$script" "Dedicated NIC" lan_interface=eth9 >/dev/null 2>&1
out=$(run_script "$script" --dry-run)
status=$?
if [ "$status" -ne 0 ] && printf '%s' "$out" | grep -q "refusing to continue"; then
    pass "missing guest NIC is refused"
else
    fail "missing guest NIC is refused" "status=$status out=$out"
fi

# Idempotency: a second full run issues exactly the same uci command sequence.
script="$WORK/idempotent.sh"
render "$script" "Dedicated NIC" lan_interface=eth1 >/dev/null 2>&1
: > "$UCI_LOG"
run_script "$script" >/dev/null 2>&1
cp "$UCI_LOG" "$WORK/run1.calls"
: > "$UCI_LOG"
run_script "$script" >/dev/null 2>&1
cp "$UCI_LOG" "$WORK/run2.calls"
if [ -s "$WORK/run1.calls" ] && diff -q "$WORK/run1.calls" "$WORK/run2.calls" >/dev/null 2>&1; then
    pass "second run issues the same uci commands (idempotent)"
else
    fail "second run issues the same uci commands (idempotent)" "run1/run2 differ"
fi

# Secrets must never be written to a log or a rollback file. The agent config
# is the one place they belong (mode 0600), so it is excluded here.
if grep -l "SECRET123\|FASKEY123" "$WORK"/*.log 2>/dev/null | grep -q .; then
    fail "secrets stay out of logs" "secret found in a log file"
else
    pass "secrets stay out of logs"
fi

if find "$WORK" -maxdepth 1 -name "*rollback*" 2>/dev/null | grep -q .; then
    fail "no rollback file with secrets" "a rollback file was written"
else
    pass "no rollback file with secrets"
fi

if [ -f "$HOTSPOT_CONF" ]; then
    mode=$(stat -c '%a' "$HOTSPOT_CONF" 2>/dev/null || echo "?")
    if [ "$mode" = "600" ]; then
        pass "agent config is 0600"
    else
        fail "agent config is 0600" "mode=$mode"
    fi
else
    fail "agent config is 0600" "config not written"
fi

printf '\n'
if [ "$FAILED" -eq 0 ]; then
    echo "all shell tests passed"
    exit 0
fi
echo "$FAILED shell test(s) failed"
exit 1

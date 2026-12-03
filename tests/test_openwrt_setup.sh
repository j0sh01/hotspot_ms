#!/bin/sh
# Sandboxed tests for the rendered OpenWrt provisioning script.
#
# uci / ip / nslookup / apk / wget / ndsctl / iw are stubbed, so this exercises
# the real generated script without touching a router.
#
# Usage: sh tests/test_openwrt_setup.sh

set -u

APP_ROOT=$(cd "$(dirname "$0")/.." && pwd)
WORK="${TMPDIR:-/tmp}/hotspot-setup-tests.$$"
STUB="$WORK/bin"
mkdir -p "$STUB" "$WORK/initd" "$WORK/etc" "$WORK/sbin"
trap 'rm -rf "$WORK"' EXIT INT TERM

FAILED=0
pass() { printf 'PASS %s\n' "$1"; }
fail() { printf 'FAIL %s: %s\n' "$1" "$2"; FAILED=$((FAILED + 1)); }

# ---------------------------------------------------------------- stubs -----
cat > "$STUB/uci" <<'STUB'
#!/bin/sh
printf '%s\n' "uci $*" >> "$UCI_LOG"
case "$1" in
  show)
    case "$2" in
      network) printf "%s\n" "network.@device[0].type='bridge'" "network.@device[0].name='br-lan'" "network.lan=interface" ;;
      wireless) printf "%s\n" "wireless.radio0=wifi-device" ;;
    esac
    ;;
  "-q")
    # -q get <key>
    if [ "$2" = "get" ]; then
      case "$3" in
        "opennds.@opennds[0]")
          [ "${UCI_OPENNDS_MISSING:-0}" = "1" ] && exit 1
          printf '%s\n' "opennds"
          ;;
        "opennds.@opennds[0].fasport") printf '%s\n' "443" ;;
        network.lan.ipaddr) printf '%s\n' "192.168.10.1" ;;
        wireless.hotspot_ap.ssid) printf '%s\n' "${WIFI_STUB_SSID:-KiliGrid}" ;;
        *) printf '%s\n' "192.168.10.1" ;;
      esac
    fi
    ;;
esac
exit 0
STUB

cat > "$STUB/ip" <<'STUB'
#!/bin/sh
# ip link show <dev> | ip route show default | ip -o link show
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
if [ "$1" = "-o" ]; then
  for dev in ${IP_CANDIDATES:-}; do
    echo "3: $dev: <BROADCAST,MULTICAST,UP> mtu 1500 qdisc fq_codel state UP"
  done
  exit 0
fi
exit 0
STUB

cat > "$STUB/nslookup" <<'STUB'
#!/bin/sh
echo "Server:		192.168.1.1"
echo "Address:	192.168.1.1:53"
echo ""
echo "Name:	portal.example.com"
echo "Address 1: 203.0.113.10"
STUB

cat > "$STUB/apk" <<'STUB'
#!/bin/sh
printf '%s\n' "apk $*" >> "$APK_LOG"
exit 0
STUB

cat > "$STUB/wget" <<'STUB'
#!/bin/sh
# Log the URL only: the POST body legitimately carries the NAS secret, so
# logging argv verbatim would fake a leak.
for arg in "$@"; do
  case "$arg" in
    http://*|https://*) printf '%s\n' "wget $arg" >> "$WGET_LOG" ;;
  esac
done
exit 0
STUB

cat > "$STUB/ndsctl" <<'STUB'
#!/bin/sh
exit 0
STUB

cat > "$STUB/iw" <<'STUB'
#!/bin/sh
echo "phy#0"
echo "	Interface phy0-ap0"
echo "		type AP"
echo "		ssid ${WIFI_STUB_SSID:-KiliGrid}"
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
export WGET_LOG="$WORK/wget.calls"
export HOTSPOT_CONF="$WORK/etc/hotspot.conf"
export INITD="$WORK/initd"
export AGENT_PATH="$WORK/sbin/hotspot_agent.sh"
export ROLLBACK_PATH="$WORK/sbin/hotspot-rollback"
export HOTSPOT_NETWORK_LOG="$WORK/network_reload.log"
export HOTSPOT_NETIFD_SETTLE=0
export HOTSPOT_SELFCHECK_DELAY=0

render() { # render <out> <mode> [overrides...]
    out="$1"; shift
    python3 "$APP_ROOT/tests/test_provision_render.py" --render "$out" "$@" >/dev/null
}

run_script() { # run_script <script> [args...]
    script="$1"; shift
    sh "$script" "$@" 2>&1
}

# --------------------------------------------------------------- tests ------
for mode in "Wi-Fi only" "Dedicated NIC" "One-armed (bench)"; do
    script="$WORK/setup-$(echo "$mode" | tr ' ()' '---').sh"
    case "$mode" in
        "Dedicated NIC") extra="lan_interface=eth1" ;;
        "One-armed (bench)") extra="lan_interface=eth0" ;;
        *) extra="" ;;
    esac
    # shellcheck disable=SC2086
    if ! render "$script" "$mode" $extra 2>/dev/null; then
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
if printf '%s' "$out" | grep -q "mode       : WI-FI ONLY"; then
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
if [ "$status" -ne 0 ] && printf '%s' "$out" | grep -q "refusing\|could not\|not found"; then
    pass "missing guest NIC is refused"
else
    fail "missing guest NIC is refused" "status=$status out=$out"
fi

# Ambiguity: two spare NICs and no lan_interface must not be guessed. Both
# candidates have to be listed so the operator can pick one.
script="$WORK/ambiguous.sh"
render "$script" "Dedicated NIC" >/dev/null 2>&1
out=$(IP_CANDIDATES="eth1 eth2" run_script "$script" --dry-run)
status=$?
if [ "$status" -ne 0 ] && printf '%s' "$out" | grep -q "ambiguous" &&
    printf '%s' "$out" | grep -q "eth1 eth2"; then
    pass "ambiguous guest NIC is refused and both are listed"
else
    fail "ambiguous guest NIC is refused and both are listed" "status=$status out=$out"
fi

# Exactly one spare NIC is the only case that may be autodetected.
out=$(IP_CANDIDATES="eth1" run_script "$script" --dry-run)
if printf '%s' "$out" | grep -q "autodetected guest NIC eth1"; then
    pass "single spare NIC is autodetected"
else
    fail "single spare NIC is autodetected" "$out"
fi

# --------------------------------------------------- full run, wifi only ----
script="$WORK/full.sh"
render "$script" "Wi-Fi only" lan_interface="" >/dev/null 2>&1
: > "$UCI_LOG"; : > "$APK_LOG"; : > "$WGET_LOG"
out=$(run_script "$script")
status=$?
if [ "$status" -eq 0 ]; then
    pass "full run exits 0 when every self-check passes"
else
    fail "full run exits 0 when every self-check passes" "status=$status out=$out"
fi

assert_uci() { # assert_uci <label> <pattern>
    if grep -qF "$2" "$UCI_LOG"; then pass "$1"; else fail "$1" "missing: $2"; fi
}

# The AP has to be a wifi-iface attached to network lan - writing an SSID onto
# the radio section produces no SSID at all.
assert_uci "wi-fi AP is a wifi-iface on network lan" "uci set wireless.hotspot_ap.network=lan"
assert_uci "wi-fi AP is enabled" "uci set wireless.hotspot_ap.disabled=0"
assert_uci "wi-fi AP is an ap on the radio" "uci set wireless.hotspot_ap.mode=ap"
assert_uci "wi-fi AP carries the portal brand SSID" "uci set wireless.hotspot_ap.ssid=KiliGrid"
if grep -q "wireless.radio0.ssid" "$UCI_LOG"; then
    fail "no SSID on the radio section" "radio0.ssid was written"
else
    pass "no SSID on the radio section"
fi
assert_uci "radio channel/country are set" "uci set wireless.radio0.channel=6"
assert_uci "radio country is set" "uci set wireless.radio0.country=TZ"

# A port-less bridge only comes up with bridge_empty.
assert_uci "empty bridge is allowed to come up" "uci set network.@device[0].bridge_empty=1"
if grep -q "network.@device\[0\].ports=" "$UCI_LOG"; then
    fail "wi-fi only bridges no ports" "a port was added in wi-fi only mode"
else
    pass "wi-fi only bridges no ports"
fi

# DHCP is the difference between a portal and a dead network.
assert_uci "DHCP pool start" "uci set dhcp.lan.start=10"
assert_uci "DHCP pool size" "uci set dhcp.lan.limit=1000"
assert_uci "DHCP lease time" "uci set dhcp.lan.leasetime=2h"
assert_uci "IPv6 DHCP is off" "uci set dhcp.lan.dhcpv6=disabled"
assert_uci "IPv6 RA is off" "uci set dhcp.lan.ra=disabled"
if grep -q "dhcp.lan.ignore='1'" "$UCI_LOG"; then
    fail "DHCP is not disabled" "dhcp.lan.ignore=1 was written"
else
    pass "DHCP is not disabled"
fi
assert_uci "dnsmasq upstream 1.1.1.1" "uci add_list dhcp.@dnsmasq[0].server=1.1.1.1"
assert_uci "dnsmasq upstream 8.8.8.8" "uci add_list dhcp.@dnsmasq[0].server=8.8.8.8"
assert_uci "dnsmasq cache is sized" "uci set dhcp.@dnsmasq[0].cachesize=1000"

# openNDS needs a literal address, not the portal hostname.
assert_uci "fasremoteip is the resolved portal IP" "uci set opennds.@opennds[0].fasremoteip=203.0.113.10"
if grep "opennds.@opennds\[0\].fasremoteip=" "$UCI_LOG" | grep -q "portal.example.com"; then
    fail "fasremoteip is not a hostname" "fasremoteip carries the name"
else
    pass "fasremoteip is not a hostname"
fi
assert_uci "fasremotefqdn keeps the name" "uci set opennds.@opennds[0].fasremotefqdn=portal.example.com"
assert_uci "fas_secure_enabled comes from the renderer" "uci set opennds.@opennds[0].fas_secure_enabled=4"
assert_uci "max clients uses the openNDS option name" "uci set opennds.@opennds[0].maxclients=140"
assert_uci "session timeout uses the openNDS option name" "uci set opennds.@opennds[0].sessiontimeout=1440"
assert_uci "payment hosts are a preauth rule" "uci add_list opennds.@opennds[0].preauthenticated_users=allow tcp port 443 to api.snippe.sh"
if grep -q "opennds.@opennds\[0\]=opennds" "$UCI_LOG"; then
    fail "openNDS section is not recreated by anonymous index" "opennds.@opennds[0] was assigned"
else
    pass "openNDS section is not recreated by anonymous index"
fi
assert_uci "portal is reachable pre-authentication" "uci add_list opennds.@opennds[0].preauthenticated_users=allow tcp port 443 to 203.0.113.10"
assert_uci "walled garden carries the gateway hosts" "api.snippe.sh"
if grep -q "walled_garden" "$UCI_LOG"; then
    fail "no invented openNDS options" "walled_garden is not an openNDS option"
else
    pass "no invented openNDS options"
fi
assert_uci "gateway interface is the bridge" "uci set opennds.@opennds[0].gatewayinterface=br-lan"

# Some images ship no `config opennds` section at all. The script has to create
# a named one, otherwise every option below fails with "uci: Invalid argument"
# and openNDS silently keeps its defaults (no FAS, no portal).
script="$WORK/opennds-missing.sh"
render "$script" "Wi-Fi only" >/dev/null 2>&1
: > "$UCI_LOG"
( export UCI_OPENNDS_MISSING=1; run_script "$script" ) >/dev/null 2>&1
assert_uci "openNDS section is created when the config has none" "uci set opennds.setup=opennds"

# The agent has to be deployed, otherwise nothing ever reports back.
if [ -f "$AGENT_PATH" ] && [ -s "$AGENT_PATH" ]; then
    pass "agent script is installed"
else
    fail "agent script is installed" "missing $AGENT_PATH"
fi
if [ -f "$AGENT_PATH" ] && grep -q "NAS_IDENTIFIER" "$AGENT_PATH"; then
    if grep -q "__AGENT_BODY__" "$AGENT_PATH"; then
        fail "agent body is the real agent" "placeholder left in the agent"
    else
        pass "agent body is the real agent"
    fi
else
    fail "agent body is the real agent" "agent has no body"
fi
if [ -f "$INITD/hotspot_agent" ] && grep -q "procd" "$INITD/hotspot_agent"; then
    pass "agent init script is installed"
else
    fail "agent init script is installed" "missing $INITD/hotspot_agent"
fi

# Rollback must be installed before changes, and executable.
if [ -x "$ROLLBACK_PATH" ] && grep -q "sysupgrade -r" "$ROLLBACK_PATH"; then
    pass "rollback command is installed"
else
    fail "rollback command is installed" "missing or not executable"
fi

# Package installs: openNDS always, Wi-Fi stack when Wi-Fi is on.
if grep -q "opennds" "$APK_LOG"; then pass "opennds is installed"; else fail "opennds is installed" "not in: $(cat "$APK_LOG")"; fi
if grep -q "wpad" "$APK_LOG"; then pass "wpad is installed for wi-fi"; else fail "wpad is installed for wi-fi" "not in: $(cat "$APK_LOG")"; fi

# Idempotency: a second full run issues exactly the same uci command sequence.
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

# A dedicated NIC run must bridge that NIC and never bridge the WAN.
script="$WORK/dedicated.sh"
render "$script" "Dedicated NIC" lan_interface=eth1 >/dev/null 2>&1
: > "$UCI_LOG"
run_script "$script" >/dev/null 2>&1
assert_uci "dedicated NIC is bridged" "uci add_list network.@device[0].ports=eth1"
if grep -q "ports=eth0" "$UCI_LOG"; then
    fail "the WAN is never bridged" "eth0 was added to the bridge"
else
    pass "the WAN is never bridged"
fi
if grep -q "uci set network.wan" "$UCI_LOG"; then
    fail "the WAN config is untouched" "network.wan was modified"
else
    pass "the WAN config is untouched"
fi

# Secrets must never be written to a log or a rollback file. The two places
# they belong are the uci config (which mirrors hotspot.conf) and the agent
# config itself (mode 0600) - those are excluded here.
if grep -l "SECRET123\|FASKEY123" "$WORK"/*.log 2>/dev/null | grep -q .; then
    fail "secrets stay out of logs" "secret found in a log file"
else
    pass "secrets stay out of logs"
fi

if grep -q "SECRET123\|FASKEY123" "$ROLLBACK_PATH" 2>/dev/null; then
    fail "secrets stay out of the rollback command" "secret in rollback script"
else
    pass "secrets stay out of the rollback command"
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

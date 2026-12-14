#!/bin/sh
# tether_guard.sh - stop a logged-in guest from relaying internet to others.
#
# A guest with a valid session can switch on the phone's own hotspot (or USB /
# Bluetooth tethering) and NAT other people's traffic through itself. The
# router still sees only that guest's MAC and IP, so openNDS never asks the
# extra devices to log in and they get internet for free.
#
# The trace the router can see is the IPv4 TTL / IPv6 hop limit. A device on the
# guest LAN is one hop away, so its packets arrive with an initial value: 64
# from Linux, Android, iOS and macOS, 128 from Windows. A relayed packet has
# already been routed once by the sharing phone, so it arrives as 63 or 127.
# Keeping 64 and >= 128 therefore keeps direct guests and drops relayed traffic.
#
# Installed by openwrt_setup.sh as /usr/sbin/hotspot-tether-guard and hooked
# into fw4 as a `script` firewall include, so it is re-applied on every firewall
# reload and at boot. fw4 only tears down its own `inet fw4` table, so the
# guard's table survives a plain reload; the script rebuilds it from scratch,
# which also keeps repeated reloads from stacking duplicate rules.
#
# Limitation: this inspects TTL, it is not deep packet inspection. A sharing
# device that rewrites TTL (some tethering apps can) is not detected.

GUARD_TABLE="hotspot_guard"
GUARD_IFACE="${HOTSPOT_GUARD_IFACE:-br-lan}"

guard_log() {
	command -v logger >/dev/null 2>&1 && logger -t hotspot-tether-guard -- "$*"
}

guard_apply() {
	if ! command -v nft >/dev/null 2>&1; then
		guard_log "nft is missing - the tethering guard is not active"
		return 1
	fi

	nft delete table inet "$GUARD_TABLE" 2>/dev/null || true
	nft add table inet "$GUARD_TABLE" || return 1
	# priority -10 runs before fw4's own forward chain, so a relayed packet is
	# dropped before any zone accept rule can let it through.
	nft add chain inet "$GUARD_TABLE" forward \
		'{ type filter hook forward priority -10 ; policy accept ; }' || return 1

	# TTL 0-63: relayed by a Linux/Android/iOS/macOS-style stack.
	nft add rule inet "$GUARD_TABLE" forward iifname "$GUARD_IFACE" \
		ip ttl 0-63 counter drop || return 1
	# TTL 65-127: relayed by a Windows-style stack (initial 128).
	nft add rule inet "$GUARD_TABLE" forward iifname "$GUARD_IFACE" \
		ip ttl 65-127 counter drop || return 1
	# Same check for IPv6 in case it is enabled on the guest LAN later.
	nft add rule inet "$GUARD_TABLE" forward iifname "$GUARD_IFACE" \
		ip6 hoplimit 0-63 counter drop || return 1
	nft add rule inet "$GUARD_TABLE" forward iifname "$GUARD_IFACE" \
		ip6 hoplimit 65-127 counter drop || return 1

	guard_log "active on $GUARD_IFACE (drops relayed TTL 0-63 and 65-127)"
	return 0
}

# The exit status is the apply result: fw4 logs a warning when an include
# fails, and openwrt_setup.sh uses the same status for its self-check.
guard_apply

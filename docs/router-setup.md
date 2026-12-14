# Router setup (one command)

This is the supported way to turn a fresh OpenWrt box into a hotspot gateway for
hotspot_ms. Three steps, one command, no manual UCI editing.

The command carries a **short-lived, single-use enrollment token** (30 minutes).
The shared secret and the openNDS FAS key are delivered inside the script over
HTTPS — never in a URL, never in a log, never in a rollback file.

---

## 1. Fill in the router on the Nas Device form

Open **Nas Device** and fill the new *Router setup* section:

| Field | Meaning |
| --- | --- |
| **LAN mode** | `Wi-Fi only` (single-NIC AP, default), `Dedicated NIC` (separate guest port, usually a USB adapter), or `One-armed (bench)` (guest and uplink share one wire, testing only). |
| **LAN interface** | Dedicated NIC only. Blank = autodetect. Never the WAN interface. |
| **LAN prefix** | CIDR bits for the guest network. Default `22`. The netmask is derived from it. |
| **DHCP start / limit / lease** | Pool start, pool size (blank = computed from the prefix, capped at 1000) and lease time (default `2h`). |
| **WAN interface** | Blank = autodetect from the default route. |
| **Wi-Fi enabled / SSID / channel / country** | The guest AP. The SSID defaults to the portal brand from Hotspot Settings. |
| **Wi-Fi encryption / key** | `none` (open portal, default) or `psk2` with a key. |
| **Wi-Fi client isolation** | On by default. |

The read-only fields below the section (**Last Provisioned On**, **Provision
Result**, **Agent Version**) are filled by the script when it finishes.

Save the record. Both secrets are generated on save if they are missing.

## 2. Copy the provisioning command

Click **Copy Provisioning Command** on the saved record.

The dialog shows two commands:

* **Download command (default)** — downloads the script to
  `/tmp/hotspot-setup-<nas>.sh`, prints its SHA-256, and stops. Compare the hash
  with the one shown in the dialog, read the script, then run the printed
  `sh /tmp/hotspot-setup-<nas>.sh`.
* **Shortcut** — `wget … | sh`, for when you already trust the portal.

Both use the portal's normal HTTPS URL with certificate verification left on.
The token expires after 30 minutes and stops working after the first download;
re-open the dialog to mint a new one.

Run the command **on the router as root**.

## 3. Watch it self-check

The script prints its plan, snapshots the config (`sysupgrade -b` to
`/tmp/hotspot-backup-*.tar.gz`), installs `/usr/sbin/hotspot-rollback` so the
snapshot can be restored with one command, applies the changes and then verifies
itself:

```
self-check summary:
  br-lan up with IP          : 192.168.10.1
  Wi-Fi AP up                : yes
  openNDS answering          : yes
  agent running              : yes
  tethering guard active     : yes
  portal reachable           : yes
```

**Check Router** on the form shows the last reported status, heartbeat, agent
version and client count. The script POSTs the same summary to
`hotspot_ms.api.portal.report_provision_result`, which fills *Provision Result*
and *Last Provisioned On*.

---

## Dry run

Every generated script accepts `--dry-run`. It runs the preflight, prints the
detected topology and exits without writing a single UCI value:

```sh
sh /tmp/hotspot-setup-<nas>.sh --dry-run
```

The **Dry Run Command** button on the form produces the same thing.

## What the script does

1. Backs up the current config with `sysupgrade -b` and installs
   `hotspot-rollback` before touching anything.
2. Installs `opennds`, `jsonfilter`, `ca-bundle` and `curl`/`uclient-fetch` with
   `apk`, warning first if the portal is not reachable. Wireless packages
   (`wpad-basic-mbedtls`, `wifi-scripts`) are installed only when Wi-Fi is
   enabled, and netifd is then restarted detached and logged — the stock image
   does not see the radio until it is.
3. Detects the WAN interface from the default route (unless pinned) and the
   guest LAN topology. It refuses to guess: a missing guest NIC is an error,
   never a silent fallback to WAN, and several spare NICs are listed instead of
   picking one.
4. Configures the guest LAN. `Wi-Fi only` reuses the stock empty `br-lan`
   (`bridge_empty`), `Dedicated NIC` bridges only the guest port.
5. Configures the Wi-Fi AP: the radio gets country, channel and HT20; a
   `wifi-iface` on `lan` carries the SSID, isolation and `none`/`psk2`. A card
   with no 2.4 GHz band is moved to channel 36 instead of failing to start.
6. Configures DHCP and DNS on the guest LAN: pool start/size/lease from the
   form, IPv4 only (DHCPv6 and RA off), dnsmasq cache with 1.1.1.1 and 8.8.8.8.
7. Configures the firewall zone and openNDS: the portal hostname is resolved to
   an IPv4 address for `fasremoteip` (and the script stops if it cannot), the
   walled garden is that IP plus the payment-provider hosts built server-side.
8. Writes `/etc/hotspot.conf` (mode 0600), installs the agent and its init
   script, installs the tethering guard and registers it as a `script` firewall
   include, then runs the self-checks and reports the result. A failed Wi-Fi or
   openNDS check prints the radio/hostapd or openNDS log lines that explain it.
   The agent also restarts openNDS when it stops answering (at most once every
   five minutes), which covers a boot where openNDS starts before the bridge.

Re-running the script is safe: it is idempotent and issues the same UCI commands
every time. The network reload is always detached and logged to
`/var/log/hotspot_network_reload.log`, so an SSH session over the WAN is never
cut.

## Tethering isolation

A logged-in guest must not be able to share its session. The script installs
`/usr/sbin/hotspot-tether-guard` and registers it as a `script` firewall
include, so fw4 runs it on every reload and at boot. It drops traffic arriving
on the guest bridge with a relayed TTL (0-63 and 65-127, i.e. anything that is
not a direct client's initial 64 or 128). A device behind the guest's own phone
hotspot therefore reaches the phone but never the internet. The guard is
skipped in `One-armed (bench)` mode, where guests share the uplink wire.

The include sets `fw4_compatible 1`. Without it fw4 ignores the section ("is not
marked as compatible with fw4, ignoring section") and never runs the guard, so
the rules only survive until the next reboot. A router provisioned before this
option existed has to run the provisioning command again.

Verify on the router:

```sh
nft list chain inet hotspot_guard forward
uci show firewall.hotspot_guard         # fw4_compatible must be '1'
```

If a tethered device still gets internet, watch what actually arrives while it
loads a page:

```sh
tcpdump -ni br-lan -vv 'ip and tcp[tcpflags] & tcp-syn != 0'
```

A TTL of 63 or 127 is relayed traffic and must be dropped. If nothing from the
tethered device shows up on `br-lan`, the phone is sharing its own mobile data
and the traffic never reaches this router, so no rule here can block it.

## Remote access over WireGuard (optional)

The management tunnel from a router to the portal server is a separate feature
with its own settings record, its own script and its own download token. It is
**off until you enable it**, and applying or removing it never re-runs the
openNDS setup.

1. Create the server side first (a small VPS is enough):

   ```ini
   # /etc/wireguard/wg0.conf on the server
   [Interface]
   Address = 10.66.0.1/24
   ListenPort = 51820
   PrivateKey = <server private key>

   # one block per router, filled in after the router prints its public key
   [Peer]
   PublicKey = <router public key>
   AllowedIPs = 10.66.0.2/32
   ```

   ```sh
   systemctl enable --now wg-quick@wg0
   # allow UDP 51820 through the VPS firewall
   ```

2. Open **WireGuard Settings** in the app and fill in *Enabled*, *Server
   Endpoint* (`host:port`), *Server Public Key*, the *Tunnel Prefix* (default
   `/24`) and *Persistent Keepalive* (default 25 s). *Allowed IPs* is optional
   and defaults to the tunnel subnet derived from the prefix.

3. Give the router its address: set **VPN IP Address** on the Nas Device, e.g.
   `10.66.0.2`. That is its end of the tunnel and the address the app already
   uses for the instant `ndsctl auth` SSH push.

4. On the Nas Device, **WireGuard Tunnel** shows a copy-paste command. It
   downloads the script to `/tmp/wireguard-setup-<nas>.sh`, prints its SHA-256
   and stops so you can review it; the command is single-use and expires in 30
      minutes. The tunnel script:

   - installs `kmod-wireguard` and `wireguard-tools`,
   - creates `/etc/wireguard/router.key` (0600, never leaves the router),
   - configures `wg0` as a client with `persistent_keepalive` and one peer,
   - adds a dedicated `wireguard` firewall zone (SSH in, no forwarding, no
     masquerade, nothing bridged to guests),
   - starts the interface and prints the peer stanza for the server:

   ```
   [Peer]
   # <nas name>
   PublicKey = <router public key>
   AllowedIPs = 10.66.0.2/32
   ```

5. Paste that stanza into the server's `wg0.conf`, `wg syncconf wg0 <(wg-quick
   strip wg0.conf)`, then `wg show` on the server lists the peer. From the
   server (or anything routed into the tunnel), `ssh root@10.66.0.2` reaches the
   router.

Useful flags on the tunnel script: `--dry-run` prints the plan without changing
anything, `--remove` deletes the interface, peers and firewall zone and stops
the service (the private key is kept). Re-running without flags is safe and
replaces the peer config in place.

Notes:

- The router dials out, so the site needs no port forwarding or public IP.
- IPv4 only (`host:port` endpoint, IPv4 tunnel address).
- The private key lives on the router only; the app never receives it.
- The script is independent: the openNDS setup script does not install or
  touch WireGuard, and this script does not touch openNDS or the guest LAN.

## Undoing it

```sh
/usr/sbin/hotspot-rollback
```

That restores the snapshot taken at the start of provisioning; reboot afterwards
to come back to the previous configuration. The snapshot lives in `/tmp`, so
copy it somewhere permanent before rebooting if you may need it later.

## Rotating secrets

**Rotate Secrets** replaces the shared secret and the FAS key together. The
router keeps working until you re-provision it, so re-run the setup command
straight away.

## Real-device acceptance checklist

Not yet executed on hardware for this branch — run through it once on a real box
before calling the feature done:

- [ ] `Wi-Fi only` on a single-NIC router: AP appears, a phone gets a DHCP lease
      from the guest subnet, and the portal opens.
- [ ] `Dedicated NIC` with a USB adapter: guests on the adapter are captured, the
      uplink port is untouched.
- [ ] `One-armed (bench)`: guests share the uplink wire, the box stays reachable
      over SSH from the guest subnet.
- [ ] Missing guest NIC aborts with the candidate list and changes nothing.
- [ ] Two spare NICs and a blank LAN interface abort with both listed instead of
      guessing.
- [ ] `--dry-run` prints the plan and leaves `uci show` unchanged.
- [ ] Second run succeeds and produces the same UCI configuration.
- [ ] `psk2` AP joins with the configured key; `none` joins without one.
- [ ] Voucher login works end to end (openNDS redirect → portal → internet).
- [ ] Tethering is blocked: log in on a phone, enable its hotspot, connect a
      second device - the second device reaches the phone but not the internet.
- [ ] `Check Router` shows `Online` with a fresh heartbeat and the agent version.
- [ ] Reboot the router: the portal comes back without re-provisioning.

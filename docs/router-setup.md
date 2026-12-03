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
   script, then runs the self-checks and reports the result. A failed Wi-Fi or
   openNDS check prints the radio/hostapd or openNDS log lines that explain it.
   The agent also restarts openNDS when it stops answering (at most once every
   five minutes), which covers a boot where openNDS starts before the bridge.

Re-running the script is safe: it is idempotent and issues the same UCI commands
every time. The network reload is always detached and logged to
`/var/log/hotspot_network_reload.log`, so an SSH session over the WAN is never
cut.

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
- [ ] `Check Router` shows `Online` with a fresh heartbeat and the agent version.
- [ ] Reboot the router: the portal comes back without re-provisioning.

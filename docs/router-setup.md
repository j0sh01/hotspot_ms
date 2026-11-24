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
| **LAN mode** | `Wi-Fi only` (single-NIC AP, default), `Dedicated NIC` (separate guest port, usually a USB adapter), or `One-armed bench` (guest and uplink share one wire, testing only). |
| **LAN interface** | Dedicated NIC only. Blank = autodetect. Never the WAN interface. |
| **LAN prefix** | CIDR bits for the guest network. Default `22`. The netmask is derived from it. |
| **DHCP start / limit / lease** | Pool start, pool size (blank = computed from the prefix, capped at 1000) and lease time (default `2h`). |
| **WAN interface** | Blank = autodetect from the default route. |
| **Wi-Fi enabled / SSID / channel / country** | The guest AP. The default SSID is `portal_brand`. |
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
`/tmp/hotspot-backup-*.tar.gz`), applies the changes and then verifies itself:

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

1. Backs up the current config with `sysupgrade -b`.
2. Detects the WAN interface from the default route (unless pinned) and the
   guest LAN topology. It refuses to guess: a missing guest NIC is an error,
   never a silent fallback to WAN.
3. Configures the guest LAN (static address, netmask from the prefix, DHCP pool
   and lease, IPv4 only — DHCPv6/RA off).
4. Configures the guest Wi-Fi AP from the form fields (radio country, channel,
   HT20, single AP on `lan`, encryption `none` unless `psk2`, client isolation).
5. Installs `opennds`, `jsonfilter`, `ca-bundle` and `curl`/`uclient-fetch` with
   `apk`. Wireless packages (`wpad-basic-mbedtls`, `wifi-scripts`) are installed
   only when Wi-Fi is enabled, then netifd is restarted detached and logged.
6. Configures the firewall zone and openNDS: the portal hostname is resolved to
   an IPv4 address for `fasremoteip`, the walled garden is the portal IP plus the
   payment-provider hostnames built server-side.
7. Writes `/etc/hotspot.conf` (mode 0600) and starts the agent.
8. Runs the self-checks and reports the result.

Re-running the script is safe: it is idempotent and issues the same UCI commands
every time.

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
- [ ] `One-armed bench`: guests share the uplink wire, the box stays reachable
      over SSH from the guest subnet.
- [ ] Missing guest NIC aborts with the candidate list and changes nothing.
- [ ] `--dry-run` prints the plan and leaves `uci show` unchanged.
- [ ] Second run succeeds and produces the same UCI configuration.
- [ ] `psk2` AP joins with the configured key; `none` joins without one.
- [ ] Voucher login works end to end (openNDS redirect → portal → internet).
- [ ] `Check Router` shows `Online` with a fresh heartbeat and the agent version.
- [ ] Reboot the router: the portal comes back without re-provisioning.

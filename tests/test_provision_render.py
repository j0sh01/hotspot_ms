"""Rendering tests for the one-command router provisioning script.

These run with plain ``python3`` (no bench site): ``frappe`` is stubbed just
enough to import ``hotspot_ms.provision`` and render the real shell template
from ``hotspot_ms/scripts/openwrt_setup.sh``.
"""

from __future__ import annotations

import re
import sys
import types
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))


# ---------------------------------------------------------------------------
# minimal frappe stub
# ---------------------------------------------------------------------------
def _install_frappe_stub(nas_doc):
    frappe = types.ModuleType("frappe")
    frappe.whitelist = lambda *a, **k: (lambda fn: fn)
    frappe.throw = lambda message, *a, **k: (_ for _ in ()).throw(Exception(message))
    frappe._ = lambda value: value

    class _DB:
        @staticmethod
        def get_single_value(doctype, field):
            if doctype == "Hotspot Settings" and field == "enable_maintenance_mode":
                return 0
            if doctype == "Hotspot Settings" and field == "portal_brand":
                return "KiliGrid"
            return None

    frappe.db = _DB()
    frappe.get_doc = lambda doctype, name=None: nas_doc
    frappe.get_all = lambda *a, **k: []
    frappe.get_single = lambda doctype: types.SimpleNamespace(payment_provider="Snippe")

    utils = types.ModuleType("frappe.utils")
    utils.cint = lambda value: int(value or 0)
    utils.flt = lambda value: float(value or 0)
    utils.get_url = lambda path="": "https://portal.example.com" + path
    utils.get_site_path = lambda *a: "/tmp"
    frappe.utils = utils

    model = types.ModuleType("frappe.model")
    document = types.ModuleType("frappe.model.document")

    class Document:  # noqa: D401
        pass

    document.Document = Document
    model.document = document
    frappe.model = model

    sys.modules["frappe"] = frappe
    sys.modules["frappe.utils"] = utils
    sys.modules["frappe.model"] = model
    sys.modules["frappe.model.document"] = document
    return frappe


class FakeNas:
    """Minimal stand-in for a Nas Device document."""

    def __init__(self, **kwargs):
        self.name = kwargs.pop("name", "OpenWrt-Test")
        self.ip_address = kwargs.pop("ip_address", "192.168.10.1")
        self.lan_mode = kwargs.pop("lan_mode", "Wi-Fi only")
        self.lan_interface = kwargs.pop("lan_interface", "")
        self.lan_prefix = kwargs.pop("lan_prefix", 22)
        self.dhcp_start = kwargs.pop("dhcp_start", 10)
        self.dhcp_limit = kwargs.pop("dhcp_limit", None)
        self.dhcp_lease = kwargs.pop("dhcp_lease", "2h")
        self.wan_interface = kwargs.pop("wan_interface", "")
        self.wifi_enabled = kwargs.pop("wifi_enabled", 1)
        self.wifi_ssid = kwargs.pop("wifi_ssid", "")
        self.wifi_channel = kwargs.pop("wifi_channel", 6)
        self.wifi_country = kwargs.pop("wifi_country", "TZ")
        self.wifi_encryption = kwargs.pop("wifi_encryption", "none")
        self.wifi_key = kwargs.pop("wifi_key", "")
        self.wifi_client_isolation = kwargs.pop("wifi_client_isolation", 1)
        self.portal_url = kwargs.pop("portal_url", "https://portal.example.com")
        self.opennds_gateway_port = kwargs.pop("opennds_gateway_port", 2050)
        self.opennds_fas_key = kwargs.pop("opennds_fas_key", "FASKEY123")
        self.shared_secret = kwargs.pop("shared_secret", "SECRET123")
        self.lan_mode = getattr(self, "lan_mode", "Wi-Fi only")
        self.lan_prefix = getattr(self, "lan_prefix", 22)
        self.extra = kwargs

    def get(self, key, default=None):
        return getattr(self, key, self.extra.get(key, default))

    def get_password(self, field, raise_exception=False):
        return getattr(self, field, "")


def _render(**kwargs):
    doc = FakeNas(**kwargs)
    _install_frappe_stub(doc)
    for mod in ("hotspot_ms.provision", "hotspot_ms"):
        sys.modules.pop(mod, None)
    from hotspot_ms import provision

    return provision.render_router_setup_script(doc.name)["script"]


# ---------------------------------------------------------------------------
# tests
# ---------------------------------------------------------------------------
def test_netmask_math():
    doc = FakeNas()
    _install_frappe_stub(doc)
    for mod in ("hotspot_ms.provision", "hotspot_ms"):
        sys.modules.pop(mod, None)
    from hotspot_ms import provision

    assert provision._netmask(22) == "255.255.252.0"
    assert provision._netmask(24) == "255.255.255.0"
    assert provision._netmask(16) == "255.255.0.0"
    assert provision._split_ipv4_cidr("192.168.10.1/22") == ("192.168.10.1", 22)
    assert provision._split_ipv4_cidr("10.0.0.1") == ("10.0.0.1", 24)


def test_dhcp_limit_from_prefix():
    doc = FakeNas()
    _install_frappe_stub(doc)
    for mod in ("hotspot_ms.provision", "hotspot_ms"):
        sys.modules.pop(mod, None)
    from hotspot_ms import provision

    assert provision._dhcp_limit_from_prefix(22, None) == 1000
    assert provision._dhcp_limit_from_prefix(22, 50) == 50
    assert provision._dhcp_limit_from_prefix(22, 5000) == 1000


def test_no_unreplaced_tokens_any_mode():
    for mode in ("Wi-Fi only", "Dedicated NIC", "One-armed (bench)"):
        script = _render(lan_mode=mode)
        leftover = re.findall(r"__[A-Z0-9_]+__", script)
        assert not leftover, f"unreplaced tokens in {mode}: {leftover}"


def test_token_substitution():
    script = _render(lan_mode="Wi-Fi only", wifi_ssid="KiliGrid Guest", wifi_encryption="psk2",
                     wifi_key="s3cret", dhcp_lease="4h")
    assert '"192.168.10.1"' in script
    assert "255.255.252.0" in script
    assert "KiliGrid Guest" in script
    assert "s3cret" in script
    assert '"4h"' in script
    assert "SECRET123" in script
    assert "FASKEY123" in script


def test_wifi_defaults():
    script = _render()
    assert 'WIFI_ENCRYPTION="none"' in script
    # Default SSID is the portal brand from Hotspot Settings, not a literal.
    assert 'WIFI_SSID="KiliGrid"' in script


def test_wifi_ap_is_a_wifi_iface_not_a_radio():
    script = _render()
    assert "uci set wireless.hotspot_ap=wifi-iface" in script
    assert "uci set wireless.hotspot_ap.network='lan'" in script
    assert "uci set wireless.hotspot_ap.mode='ap'" in script
    assert "uci set wireless.hotspot_ap.disabled='0'" in script
    # A radio section carries channel/country, never an SSID or a key.
    assert "wireless.radio0.ssid" not in script
    assert "wireless.radio0.encryption" not in script
    assert "wireless.radio0.key" not in script


def test_open_network_has_no_key():
    script = _render(wifi_encryption="none")
    assert "uci set wireless.hotspot_ap.encryption='none'" in script
    assert "uci -q delete wireless.hotspot_ap.key" in script


def test_dhcp_pool_comes_from_the_fields():
    script = _render(dhcp_start=50, dhcp_limit=120, dhcp_lease="4h")
    assert 'DHCP_START="50"' in script
    assert 'DHCP_LIMIT="120"' in script
    assert 'DHCP_LEASE="4h"' in script
    assert 'uci set dhcp.lan.start="$DHCP_START"' in script
    assert 'uci set dhcp.lan.limit="$DHCP_LIMIT"' in script
    assert 'uci set dhcp.lan.leasetime="$DHCP_LEASE"' in script
    # DHCP must never be switched off on the guest LAN.
    assert "dhcp.lan.ignore='1'" not in script


def test_dhcp_limit_defaults_from_prefix():
    assert _render(lan_prefix=22).count('DHCP_LIMIT="1000"') == 1
    assert _render(lan_prefix=24).count('DHCP_LIMIT="254"') == 1


def test_ipv4_only():
    script = _render()
    assert "uci set dhcp.lan.dhcpv6='disabled'" in script
    assert "uci set dhcp.lan.ra='disabled'" in script
    assert "uci set network.lan.ip6assign='0'" in script
    assert "1.1.1.1" in script and "8.8.8.8" in script


def test_opennds_uses_the_resolved_portal_ip():
    script = _render()
    assert 'uci set opennds.@opennds[0].fasremoteip="$PORTAL_IP"' in script
    assert 'uci set opennds.@opennds[0].fasremotefqdn="$PORTAL_HOST"' in script
    # fas_secure_enabled is 4 for an https portal.
    assert 'FAS_SECURE="4"' in script
    # Payment hosts are allowed pre-authentication with real openNDS options.
    assert (
        'uci add_list opennds.@opennds[0].preauthenticated_users="allow tcp port 443 to $host"'
        in script
    )
    assert 'PAYMENT_HOSTS="api.snippe.sh"' in script
    # A section must never be recreated by anonymous index - uci cannot do that,
    # which silently left every option at its default.
    assert "uci set opennds.@opennds[0]=opennds" not in script
    assert "uci set opennds.setup=opennds" in script


def test_wan_is_autodetected_unless_pinned():
    assert 'WAN_IFACE=""' in _render()
    assert "ip route show default" in _render()
    assert 'WAN_IFACE="eth5"' in _render(wan_interface="eth5")
    # The WAN must never be hardcoded.
    assert 'WAN_IFACE="eth0"' not in _render()


def test_lan_mode_reaches_the_script():
    for mode in ("Wi-Fi only", "Dedicated NIC", "One-armed (bench)"):
        assert f'LAN_MODE_REQUESTED="{mode}"' in _render(lan_mode=mode)


def test_wifi_only_uses_the_empty_bridge():
    script = _render(lan_mode="Wi-Fi only")
    # A port-less bridge only comes up with bridge_empty.
    assert "bridge_empty" in script
    assert "='1'" in script


def test_agent_is_embedded():
    agent = (APP_ROOT / "hotspot_ms" / "scripts" / "hotspot_agent.sh").read_text(encoding="utf-8")
    script = _render()
    marker = [line for line in agent.splitlines() if "urlencode()" in line][0]
    assert marker in script
    assert "__AGENT_BODY__" not in script
    assert "etc/init.d/hotspot_agent" in script or '"$INITD/hotspot_agent"' in script


def test_tether_guard_is_embedded():
    guard = (APP_ROOT / "hotspot_ms" / "scripts" / "tether_guard.sh").read_text(encoding="utf-8")
    script = _render()
    marker = [line for line in guard.splitlines() if "GUARD_TABLE=" in line][0]
    assert marker in script
    assert "__TETHER_GUARD_BODY__" not in script
    assert 'TETHER_GUARD_ENABLED="1"' in script
    assert 'uci set firewall.hotspot_guard.type=' in script
    # fw4 silently skips a script include without fw4_compatible, so the guard
    # would only exist until the next reboot.
    assert "uci set firewall.hotspot_guard.fw4_compatible='1'" in script
    assert 'uci set firewall.hotspot_guard.path="$GUARD_PATH"' in script


def test_tether_guard_is_off_for_one_armed():
    script = _render(lan_mode="One-armed (bench)")
    assert 'TETHER_GUARD_ENABLED="0"' in script


def test_rollback_is_installed():
    script = _render()
    assert "hotspot-rollback" in script
    assert "sysupgrade -r" in script
    # The rollback command must exist before the first uci write.
    assert script.index("hotspot-rollback") < script.index("uci -q set network.lan=interface")


def test_old_record_migration():
    """The patch moves old records onto lan_mode/lan_prefix without data loss."""
    doc = FakeNas(ip_address="10.10.0.1/22", lan_interface="eth1", lan_mode=None, lan_prefix=None)
    frappe = _install_frappe_stub(doc)
    calls = {}

    frappe.db.exists = lambda doctype, name=None: True
    # frappe.get_all returns attribute-accessible rows, not plain dicts.
    frappe.get_all = lambda *a, **k: [
        types.SimpleNamespace(name="Old-Router", ip_address="10.10.0.1/22",
                              lan_interface="eth1", lan_mode=None, lan_prefix=None),
        types.SimpleNamespace(name="Wifi-Router", ip_address="192.168.10.1",
                              lan_interface="br-lan", lan_mode=None, lan_prefix=None),
    ]
    frappe.db.set_value = lambda dt, name, values, **k: calls.update({name: values})
    frappe.db.commit = lambda: None

    sys.modules.pop("hotspot_ms.patches.v1_nas_device_router_setup", None)
    from hotspot_ms.patches import v1_nas_device_router_setup as patch

    patch.execute()

    assert calls["Old-Router"]["ip_address"] == "10.10.0.1"
    assert calls["Old-Router"]["lan_prefix"] == 22
    assert calls["Old-Router"]["lan_mode"] == "Dedicated NIC"
    assert calls["Wifi-Router"]["lan_mode"] == "Wi-Fi only"
    assert calls["Wifi-Router"]["lan_prefix"] == 22


def test_netmask_all_prefixes():
    frappe = _install_frappe_stub(FakeNas())
    sys.modules.pop("hotspot_ms.provision", None)
    from hotspot_ms import provision

    assert provision._netmask(8) == "255.0.0.0"
    assert provision._netmask(16) == "255.255.0.0"
    assert provision._netmask(20) == "255.255.240.0"
    assert provision._netmask(23) == "255.255.254.0"
    assert provision._netmask(24) == "255.255.255.0"
    assert provision._netmask(30) == "255.255.255.252"


def test_wifi_psk2_carries_key():
    script = _render(wifi_encryption="psk2", wifi_key="s3cret")
    assert 'WIFI_ENCRYPTION="psk2"' in script
    assert 'WIFI_KEY="s3cret"' in script


def test_dedicated_nic_uses_given_interface():
    script = _render(lan_mode="Dedicated NIC", lan_interface="eth1")
    assert 'LAN_PHY="eth1"' in script
    assert "kmod-usb-net" in script


def test_wifi_only_has_no_lan_nic():
    script = _render(lan_mode="Wi-Fi only")
    assert 'LAN_PHY="br-lan"' in script
    assert "kmod-usb-net" not in script


def test_dry_run_exits_before_changes():
    script = _render()
    assert '--dry-run' in script
    dry_run_exit = script.index('dry run: preflight passed')
    first_uci = script.index("uci -q set network.lan=interface")
    assert dry_run_exit < first_uci, "dry run must exit before the first uci write"


def test_validate_rejects_unusable_lan_address():
    doc = FakeNas(ip_address="10.10.0.0", lan_prefix=22)
    _install_frappe_stub(doc)
    sys.modules.pop("hotspot_ms.provision", None)
    from hotspot_ms.hotspot_ms.doctype.nas_device import nas_device

    def check(ip):
        doc.ip_address = ip
        try:
            nas_device.NasDevice.validate(doc)
        except Exception as exc:
            return str(exc)
        return None

    assert "network address" in check("10.10.0.0"), "the subnet network address is not assignable"
    assert "broadcast address" in check("10.10.3.255")
    assert check("10.10.0.1") is None, "a host address must save"
    assert check("10.10.2.7") is None
    assert "IPv4" in check("not-an-ip")


def _cli(argv):
    """--render <out.sh> <mode> [key=value ...] writes a rendered script."""
    import json as _json

    out = Path(argv[1])
    mode = argv[2]
    overrides = {}
    for item in argv[3:]:
        key, _, value = item.partition("=")
        overrides[key] = value
    out.write_text(_render(lan_mode=mode, **overrides), encoding="utf-8")
    print(_json.dumps({"ok": True, "path": str(out)}))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--render":
        _cli(sys.argv[1:])
        raise SystemExit(0)

    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"FAIL {name}: {exc}")
    sys.exit(1 if failures else 0)

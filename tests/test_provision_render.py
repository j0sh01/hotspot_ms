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
        self.ip_address = kwargs.pop("ip_address", "192.168.10.1/22")
        self.lan_mode = kwargs.pop("lan_mode", "Wi-Fi only")
        self.lan_interface = kwargs.pop("lan_interface", "")
        self.lan_prefix = kwargs.pop("lan_prefix", None)
        self.dhcp_start = kwargs.pop("dhcp_start", 10)
        self.dhcp_limit = kwargs.pop("dhcp_limit", None)
        self.dhcp_lease = kwargs.pop("dhcp_lease", "2h")
        self.wan_interface = kwargs.pop("wan_interface", "")
        self.wifi_enabled = kwargs.pop("wifi_enabled", 1)
        self.wifi_ssid = kwargs.pop("wifi_ssid", "portal_brand")
        self.wifi_channel = kwargs.pop("wifi_channel", 6)
        self.wifi_country = kwargs.pop("wifi_country", "TZ")
        self.wifi_encryption = kwargs.pop("wifi_encryption", "none")
        self.wifi_key = kwargs.pop("wifi_key", "")
        self.wifi_client_isolation = kwargs.pop("wifi_client_isolation", 1)
        self.portal_url = kwargs.pop("portal_url", "https://portal.example.com")
        self.opennds_gateway_port = kwargs.pop("opennds_gateway_port", 2050)
        self.opennds_fas_key = kwargs.pop("opennds_fas_key", "FASKEY123")
        self.shared_secret = kwargs.pop("shared_secret", "SECRET123")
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
    for mode in ("Wi-Fi only", "Dedicated NIC", "One-armed bench"):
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
    assert "uci set wireless.radio0.encryption='none'" in script
    assert 'WIFI_SSID="portal_brand"' in script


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

"""Rendering tests for the dedicated WireGuard tunnel script.

Runs with plain ``python3`` (no bench site): ``frappe`` is stubbed just enough
to import ``hotspot_ms.wireguard`` and render the real shell template from
``hotspot_ms/scripts/wireguard_setup.sh``.
"""

from __future__ import annotations

import re
import sys
import types
from pathlib import Path
from textwrap import dedent

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))


def _install_frappe_stub(settings, nas):
    frappe = types.ModuleType("frappe")
    frappe.whitelist = lambda *a, **k: (lambda fn: fn)
    frappe.throw = lambda message, *a, **k: (_ for _ in ()).throw(Exception(message))
    frappe._ = lambda value: value
    frappe.get_single = lambda doctype: settings
    frappe.get_doc = lambda doctype, name=None: nas
    frappe.has_permission = lambda *a, **k: True
    frappe.scrub = lambda value: re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_")
    frappe.db = types.SimpleNamespace(exists=lambda doctype, name: True)
    frappe.local = types.SimpleNamespace(response={})
    frappe.logger = lambda *a, **k: types.SimpleNamespace(warning=lambda *x: None)
    frappe.cache = lambda: types.SimpleNamespace(
        set_value=lambda *a, **k: None,
        get_value=lambda *a, **k: None,
        delete_value=lambda *a, **k: None,
    )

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


class FakeSettings:
    def __init__(self, **kwargs):
        self.enabled = kwargs.pop("enabled", 1)
        self.server_endpoint = kwargs.pop("server_endpoint", "vps.example.com:51820")
        self.server_public_key = kwargs.pop("server_public_key", "SERVERKEY0000=")
        self.tunnel_prefix = kwargs.pop("tunnel_prefix", 24)
        self.keepalive = kwargs.pop("keepalive", 25)
        self.allowed_ips = kwargs.pop("allowed_ips", "")
        self.extra = kwargs

    def get(self, key, default=None):
        return getattr(self, key, self.extra.get(key, default))


class FakeNas:
    def __init__(self, vpn_ip_address="10.66.0.2"):
        self.name = "OpenWrt-Test"
        self.vpn_ip_address = vpn_ip_address

    def get(self, key, default=None):
        return getattr(self, key, default)


def _render(settings=None, nas=None):
    settings = settings or FakeSettings()
    nas = nas or FakeNas()
    _install_frappe_stub(settings, nas)
    for mod in ("hotspot_ms.wireguard", "hotspot_ms.provision", "hotspot_ms"):
        sys.modules.pop(mod, None)
    from hotspot_ms import wireguard

    return wireguard.render_setup_script(nas.name)


def _expect_error(settings=None, nas=None):
    try:
        _render(settings=settings, nas=nas)
    except Exception as exc:  # noqa: BLE001 - the message is what matters
        return str(exc)
    raise AssertionError("rendering should have been refused")


def test_renders_the_tunnel_for_one_router():
    rendered = _render()
    script = rendered["script"]
    assert "SERVERKEY0000=" in script
    assert 'WG_ADDRESS="10.66.0.2/24"' in script
    assert 'WG_ALLOWED_IPS="10.66.0.0/24"' in script
    assert 'WG_ENDPOINT_HOST="vps.example.com"' in script
    assert 'WG_ENDPOINT_PORT="51820"' in script
    assert 'WG_KEEPALIVE="25"' in script
    assert "__WG_" not in script
    assert rendered["address"] == "10.66.0.2/24"


def test_prefix_can_come_from_the_vpn_ip():
    rendered = _render(nas=FakeNas("10.66.5.2/29"))
    script = rendered["script"]
    assert 'WG_ADDRESS="10.66.5.2/29"' in script
    assert 'WG_ALLOWED_IPS="10.66.5.0/29"' in script


def test_allowed_ips_can_be_overridden():
    rendered = _render(settings=FakeSettings(allowed_ips="10.99.0.0/16"))
    assert 'WG_ALLOWED_IPS="10.99.0.0/16"' in rendered["script"]


def test_disabled_settings_are_refused():
    message = _expect_error(settings=FakeSettings(enabled=0))
    assert "not enabled" in message


def test_missing_vpn_ip_is_refused():
    message = _expect_error(nas=FakeNas(""))
    assert "VPN IP Address" in message


def test_malformed_endpoint_is_refused():
    message = _expect_error(settings=FakeSettings(server_endpoint="vps.example.com"))
    assert "host:port" in message


def test_script_only_touches_wireguard():
    """The tunnel is provisioned on its own: no openNDS, no guest LAN."""
    script = _render()["script"]
    # Comments may mention it; the commands must not touch it.
    code = "\n".join(
        line for line in script.splitlines() if not line.lstrip().startswith("#")
    ).lower()
    for unrelated in ("opennds", "br-lan", "dhcp", "fas"):
        assert unrelated not in code
    assert "--dry-run" in script
    assert "--remove" in script
    assert dedent(script.splitlines()[0]).startswith("#!/bin/sh")


if __name__ == "__main__":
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

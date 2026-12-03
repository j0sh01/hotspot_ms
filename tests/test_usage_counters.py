"""Usage-counter tests for the portal's openNDS parsing.

openNDS prints per-session traffic in kB (src/util.c divides the iptables byte
counters by 1024), while Hotspot Session stores octets. These tests pin that
conversion down with a fixture shaped like real ``ndsctl json`` v10.3.1 output.

They run with plain ``python3`` (no bench site): ``frappe`` is stubbed just
enough to import the real ``hotspot_ms.api.portal`` module.
"""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))


# ---------------------------------------------------------------------------
# minimal frappe stub
# ---------------------------------------------------------------------------
def _install_frappe_stub():
    frappe = types.ModuleType("frappe")
    frappe.whitelist = lambda *a, **k: (lambda fn: fn)
    frappe.throw = lambda message, *a, **k: (_ for _ in ()).throw(Exception(message))
    frappe._ = lambda value: value
    frappe.parse_json = json.loads
    frappe.as_json = json.dumps

    class _DB:
        @staticmethod
        def get_single_value(doctype, field):
            return None

        @staticmethod
        def get_value(*a, **k):
            return None

        @staticmethod
        def exists(*a, **k):
            return False

        @staticmethod
        def commit():
            return None

        @staticmethod
        def set_value(*a, **k):
            return None

    frappe.db = _DB()
    frappe.get_doc = lambda doctype, name=None: types.SimpleNamespace(name=name)
    frappe.get_all = lambda *a, **k: []
    frappe.get_single = lambda doctype: types.SimpleNamespace(payment_provider="Snippe")

    utils = types.ModuleType("frappe.utils")
    utils.cint = lambda value: int(value or 0)
    utils.flt = lambda value: float(value or 0)
    utils.add_to_date = lambda *a, **k: None
    utils.get_datetime = lambda value=None: value
    utils.now_datetime = lambda: None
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


def _portal():
    _install_frappe_stub()
    for mod in ("hotspot_ms.api.portal", "hotspot_ms.defaults", "hotspot_ms.provision", "hotspot_ms"):
        sys.modules.pop(mod, None)
    from hotspot_ms.api import portal

    return portal


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
# Trimmed from real `ndsctl json` on openNDS 10.3.1: string values, MAC-keyed
# clients, session traffic in kB.
NDSCTL_JSON = {
    "client_list_length": "2",
    "clients": {
        "AA:BB:CC:DD:EE:01": {
            "gatewayname": "Kili%20Kitonga",
            "gatewayaddress": "10.10.0.1",
            "version": "10.3.1",
            "mac": "AA:BB:CC:DD:EE:01",
            "ip": "10.10.0.2",
            "session_start": "1700000000",
            "session_end": "null",
            "last_active": "1700000600",
            "token": "8729c1d1de2a033cce3e4f",
            "state": "authenticated",
            "download_this_session": "3072",
            "download_session_avg": "40.96",
            "upload_this_session": "1024",
            "upload_session_avg": "13.65",
        },
        "AA:BB:CC:DD:EE:02": {
            "mac": "AA:BB:CC:DD:EE:02",
            "ip": "10.10.0.3",
            "state": "preauthenticated",
            "download_this_session": "0",
            "upload_this_session": "0",
        },
    },
}


def _records(payload=NDSCTL_JSON):
    return _portal()._records_from_router_state(payload)


# ---------------------------------------------------------------------------
# tests
# ---------------------------------------------------------------------------
def test_session_kb_is_scaled_to_octets():
    """3 MB down + 1 MB up arrives as 3072/1024 kB and must become bytes."""
    records = _records()
    assert len(records) == 1, records
    rec = records[0]
    assert rec["mac_address"] == "aa:bb:cc:dd:ee:01"  # normalised to lowercase
    assert rec["output_octets"] == 3072 * 1024, rec
    assert rec["input_octets"] == 1024 * 1024, rec


def test_usage_becomes_the_real_number_of_megabytes():
    """The regression: 4 MB of traffic used to be stored as 0.0 MB."""
    portal = _portal()
    rec = _records()[0]
    assert portal._to_mb(rec["input_octets"] + rec["output_octets"]) == 4.0


def test_preauthenticated_clients_are_not_billed():
    macs = [rec["mac_address"] for rec in _records()]
    assert "AA:BB:CC:DD:EE:02" not in macs, macs


def test_byte_counters_from_other_producers_are_not_scaled():
    """Only the kB fields are scaled; the byte-named fallbacks stay as they are."""
    records = _records(
        {
            "clients": {
                "aa:bb:cc:dd:ee:03": {
                    "state": "authenticated",
                    "input_octets": 1234,
                    "output_octets": 5678,
                }
            }
        }
    )
    assert records[0]["input_octets"] == 1234, records
    assert records[0]["output_octets"] == 5678, records


def test_router_body_as_json_text_is_parsed():
    """The agent POSTs ndsctl output as a urlencoded string, not an object."""
    records = _records(json.dumps(NDSCTL_JSON))
    assert len(records) == 1, records
    assert records[0]["output_octets"] == 3072 * 1024


def test_empty_router_state_yields_no_records():
    assert _records({}) == []
    assert _records("") == []
    assert _records(json.dumps({"clients": {}})) == []


def test_missing_counters_count_as_zero():
    records = _records({"clients": {"aa:bb:cc:dd:ee:04": {"state": "authenticated"}}})
    assert records[0]["input_octets"] == 0
    assert records[0]["output_octets"] == 0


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

    print(f"{7 - failures if failures <= 7 else 0} passed, {failures} failed")
    raise SystemExit(1 if failures else 0)

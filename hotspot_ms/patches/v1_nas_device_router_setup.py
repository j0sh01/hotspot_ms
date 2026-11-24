"""Fold the old one-off NAS fields into the real Router setup fields.

Before this patch the only topology hints were ``lan_interface`` and an
``ip_address`` that sometimes carried a CIDR suffix. Both are migrated in place
so existing routers keep working without anyone touching the form:

* ``lan_interface = "eth1"``            -> ``lan_mode = "Dedicated NIC"``
* ``ip_address = "192.168.10.1/22"``    -> ``ip_address = 192.168.10.1`` and
                                           ``lan_prefix = 22``
* Wi-Fi-only records (no LAN interface) keep ``br-lan`` and get the defaults.
"""

from __future__ import annotations

import frappe
from frappe.utils import cint


def execute() -> None:
	if not frappe.db.exists("DocType", "Nas Device"):
		return

	rows = frappe.get_all(
		"Nas Device",
		fields=["name", "ip_address", "lan_interface", "lan_mode", "lan_prefix"],
		ignore_permissions=True,
	)

	for row in rows:
		updates: dict[str, object] = {}

		ip_address = (row.ip_address or "").strip()
		if "/" in ip_address:
			address, _, bits = ip_address.partition("/")
			updates["ip_address"] = address.strip()
			updates["lan_prefix"] = cint(bits) or 22

		if not (row.lan_mode or "").strip():
			lan_interface = (row.lan_interface or "").strip()
			updates["lan_mode"] = "Dedicated NIC" if lan_interface and lan_interface != "br-lan" else "Wi-Fi only"

		if not cint(row.lan_prefix) and "lan_prefix" not in updates:
			updates["lan_prefix"] = 22

		if updates:
			frappe.db.set_value("Nas Device", row.name, updates, update_modified=False)

	frappe.db.commit()

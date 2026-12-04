# Copyright (c) 2026, Sydney Kibanga and contributors
# For license information, please see license.txt
"""WireGuard management tunnel.

Deliberately separate from the router provisioning flow: settings live in the
*WireGuard Settings* single DocType, and each router downloads its own tunnel
script with its own single-use enrollment token. The script only touches
WireGuard, so applying or removing it never re-runs the openNDS setup.

The tunnel address of a router is its Nas Device ``vpn_ip_address`` - the same
address ``portal.py`` uses for the instant ``ndsctl auth`` SSH push.
"""

from __future__ import annotations

import hashlib
from ipaddress import ip_network
from pathlib import Path
from urllib.parse import quote

import frappe
from frappe.utils import cint

from hotspot_ms import provision

SETTINGS_DOCTYPE = "WireGuard Settings"
TEMPLATE_PATH = Path(__file__).resolve().parent / "scripts" / "wireguard_setup.sh"


def tunnel_params(nas_name: str) -> dict:
	"""Resolve the settings and the router's address, or explain what is missing."""
	settings = frappe.get_single(SETTINGS_DOCTYPE)

	if not settings.get("enabled"):
		frappe.throw(
			frappe._("WireGuard is not enabled. Turn it on in WireGuard Settings first.")
		)

	endpoint = (settings.get("server_endpoint") or "").strip()
	host, _, port = endpoint.rpartition(":")
	if not host or not port.isdigit():
		frappe.throw(
			frappe._("WireGuard Settings: Server Endpoint must be host:port.")
		)

	server_public_key = (settings.get("server_public_key") or "").strip()
	if not server_public_key:
		frappe.throw(frappe._("WireGuard Settings: Server Public Key is missing."))

	doc = frappe.get_doc("Nas Device", nas_name)
	vpn_ip = (doc.get("vpn_ip_address") or "").strip()
	if not vpn_ip:
		frappe.throw(
			frappe._(
				"Set the VPN IP Address on {0} first - it is this router's end of the tunnel."
			).format(nas_name)
		)

	prefix = cint(settings.get("tunnel_prefix")) or 24
	if "/" in vpn_ip:
		vpn_ip, _, explicit_prefix = vpn_ip.partition("/")
		prefix = cint(explicit_prefix) or prefix

	try:
		network = ip_network(f"{vpn_ip}/{prefix}", strict=False)
	except ValueError:
		frappe.throw(
			frappe._("VPN IP Address {0} is not a valid IPv4 tunnel address.").format(vpn_ip)
		)

	allowed_ips = (settings.get("allowed_ips") or "").strip() or str(network)

	return {
		"nas": nas_name,
		"endpoint": endpoint,
		"endpoint_host": host,
		"endpoint_port": port,
		"server_public_key": server_public_key,
		"address": f"{vpn_ip}/{prefix}",
		"allowed_ips": allowed_ips,
		"keepalive": cint(settings.get("keepalive")) or 25,
	}


def render_setup_script(nas_name: str) -> dict:
	"""Render the tunnel script for one router from the real template."""
	params = tunnel_params(nas_name)
	script = TEMPLATE_PATH.read_text(encoding="utf-8")

	replacements = {
		"__WG_NAS__": params["nas"],
		"__WG_ENDPOINT__": params["endpoint"],
		"__WG_ENDPOINT_HOST__": params["endpoint_host"],
		"__WG_ENDPOINT_PORT__": params["endpoint_port"],
		"__WG_SERVER_PUBLIC_KEY__": params["server_public_key"],
		"__WG_ADDRESS__": params["address"],
		"__WG_ALLOWED_IPS__": params["allowed_ips"],
		"__WG_KEEPALIVE__": str(params["keepalive"]),
	}
	for token, value in replacements.items():
		script = script.replace(token, value)

	leftover = [token for token in replacements if token in script]
	if leftover:
		frappe.throw(
			frappe._("WireGuard template has unreplaced tokens: {0}").format(
				", ".join(leftover)
			)
		)

	return {"script": script, **params}


@frappe.whitelist()
def get_setup_command(name: str) -> dict:
	"""Build the copy-paste command that fetches and runs this router's tunnel script."""
	if not frappe.has_permission("Nas Device", "write", name):
		frappe.throw(
			frappe._("You need write permission on this Nas Device."),
			frappe.PermissionError,
		)

	# Render before minting the token: a broken setting must not burn it.
	rendered = render_setup_script(name)
	script = rendered["script"]

	# Local import: nas_device already imports provision, keep module loading flat.
	from hotspot_ms.hotspot_ms.doctype.nas_device.nas_device import _router_reachable_url

	portal_url = _router_reachable_url(frappe.get_doc("Nas Device", name))
	token = provision.create_enrollment_token(name, kind="wireguard")
	endpoint = f"{portal_url}/api/method/hotspot_ms.wireguard.download_setup_script"
	download_url = f"{endpoint}?name={quote(name)}&token={quote(token)}"
	target = f"/tmp/wireguard-setup-{frappe.scrub(name)}.sh"

	return {
		"ok": True,
		"command": (
			f'wget -O {target} "{download_url}" '
			f"&& sha256sum {target} "
			f'&& echo "Review the script, then run: sh {target}"'
		),
		"pipe_command": f'wget -qO- "{download_url}" | sh',
		"dry_run_command": (
			f'wget -O {target} "{download_url}" '
			f"&& sha256sum {target} "
			f"&& sh {target} --dry-run"
		),
		"script_path": target,
		"sha256": hashlib.sha256(script.encode("utf-8")).hexdigest(),
		"address": rendered["address"],
		"endpoint": rendered["endpoint"],
		"expires_in_minutes": provision.enrollment_token_ttl_seconds() // 60,
	}


@frappe.whitelist(allow_guest=True)
def download_setup_script(name: str, token: str | None = None):
	"""Serve the tunnel script to a router that presents a valid enrollment token."""
	if not frappe.db.exists("Nas Device", name):
		frappe.local.response["http_status_code"] = 404
		return "NAS Device Not Found"

	if not provision.consume_enrollment_token(token, name, kind="wireguard"):
		frappe.logger("hotspot_ms").warning(
			f"rejected wireguard script download for {name}"
		)
		frappe.local.response["http_status_code"] = 403
		return "Unauthorized"

	script = render_setup_script(name).get("script", "")
	frappe.local.response["filename"] = f"wireguard-setup-{frappe.scrub(name)}.sh"
	frappe.local.response["filecontent"] = script
	frappe.local.response["content_type"] = "text/plain"
	frappe.local.response["type"] = "download"

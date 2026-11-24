# Copyright (c) 2026, Sydney Kibanga and contributors
# For license information, please see license.txt

import hashlib
import hmac
import secrets
import string
from urllib.parse import quote

import frappe
from frappe.model.document import Document

from hotspot_ms import provision


class NasDevice(Document):
	def validate(self):
		if not self.shared_secret:
			self.shared_secret = _random_key(24)
		if not (self.opennds_fas_key or "").strip():
			self.opennds_fas_key = _random_key(24)
		if not (self.lan_mode or "").strip():
			self.lan_mode = "Wi-Fi only"
		self.lan_prefix = int(self.lan_prefix or 22)
		if not (self.dhcp_lease or "").strip():
			self.dhcp_lease = "2h"
		if not (self.wifi_country or "").strip():
			self.wifi_country = "TZ"
		if not (self.wifi_ssid or "").strip():
			self.wifi_ssid = "portal_brand"


def _random_key(length: int = 24) -> str:
	alphabet = string.ascii_letters + string.digits
	return "".join(secrets.choice(alphabet) for _ in range(length))


def _get_doc_secret(doc) -> str:
	try:
		secret = doc.get_password("shared_secret", raise_exception=False)
		if secret:
			return secret
	except Exception:
		pass
	return (doc.get("shared_secret") or "").strip()


def _router_reachable_url(doc) -> str:
	"""Prefer the operator-set portal URL: the router must be able to reach it."""
	return ((doc.get("portal_url") or "").strip() or frappe.utils.get_url()).rstrip("/")


def _script_sha256(name: str) -> str:
	script = provision.render_router_setup_script(name).get("script", "")
	return hashlib.sha256(script.encode("utf-8")).hexdigest()


@frappe.whitelist()
def get_provisioning_script(name: str) -> dict:
	"""Return the full router setup script so it can be reviewed before running."""
	if not frappe.has_permission("Nas Device", "write", name):
		frappe.throw("You need write permission on this Nas Device.", frappe.PermissionError)

	return {"ok": True, **provision.render_router_setup_script(name)}


@frappe.whitelist()
def get_provisioning_command(name: str) -> dict:
	"""Build the one-command provisioning instructions for a router.

	The command carries a short-lived, single-use enrollment token instead of
	the long-lived shared secret. The script (which does embed the secret and
	the FAS key) is fetched over the portal's normal HTTPS URL with certificate
	verification left on.
	"""
	if not frappe.has_permission("Nas Device", "write", name):
		frappe.throw("You need write permission on this Nas Device.", frappe.PermissionError)

	doc = frappe.get_doc("Nas Device", name)
	if not _get_doc_secret(doc):
		frappe.throw("This Nas Device has no Shared Secret yet. Save it first.")

	token = provision.create_enrollment_token(doc.name)
	endpoint = (
		f"{_router_reachable_url(doc)}/api/method/"
		"hotspot_ms.hotspot_ms.doctype.nas_device.nas_device.download_provisioning_script"
	)
	download_url = f"{endpoint}?name={quote(doc.name)}&token={quote(token)}"
	target = f"/tmp/hotspot-setup-{frappe.scrub(doc.name)}.sh"

	# Default flow: download, show the checksum, then run - the operator sees
	# exactly what will execute.
	command = (
		f'wget -O {target} "{download_url}" '
		f"&& sha256sum {target} "
		f'&& echo "Review the script, then run: sh {target}"'
	)
	# Shortcut for operators who already trust the portal.
	pipe_command = f'wget -qO- "{download_url}" | sh'

	return {
		"ok": True,
		"command": command,
		"pipe_command": pipe_command,
		"script_path": target,
		"sha256": _script_sha256(name),
		"expires_in_minutes": provision.enrollment_token_ttl_seconds() // 60,
		"secret_warning": "Anyone with this command can provision the router for the next 30 minutes. Do not paste it into chat.",
	}


@frappe.whitelist(allow_guest=True)
def download_provisioning_script(name: str, token: str | None = None):
	"""Serve the setup script to a router that holds a valid enrollment token.

	The token is single-use and expires after 30 minutes; the shared secret is
	no longer accepted in the URL.
	"""
	if not frappe.db.exists("Nas Device", name):
		frappe.local.response["http_status_code"] = 404
		return "NAS Device Not Found"

	doc = frappe.get_doc("Nas Device", name)
	if not _get_doc_secret(doc):
		frappe.local.response["http_status_code"] = 409
		return "NAS Device has no shared secret configured"

	if not provision.consume_enrollment_token(token, doc.name):
		_audit_download(name, ok=False)
		frappe.local.response["http_status_code"] = 403
		return "Unauthorized"

	_audit_download(name, ok=True)
	frappe.response["type"] = "text"
	frappe.response["content_type"] = "text/plain"
	return provision.render_router_setup_script(name).get("script", "")


def _audit_download(name: str, ok: bool) -> None:
	"""Record who fetched a script; never record the token or the secret."""
	try:
		frappe.get_doc(
			{
				"doctype": "Comment",
				"comment_type": "Info",
				"reference_doctype": "Nas Device",
				"reference_name": name,
				"content": (
					"Provisioning script downloaded"
					if ok
					else "Provisioning script download rejected (invalid or used token)"
				),
			}
		).insert(ignore_permissions=True)
	except Exception:
		frappe.logger("hotspot_ms").info(
			f"provisioning download for {name} ok={ok} by {frappe.session.user}"
		)


@frappe.whitelist()
def rotate_secrets(name: str) -> dict:
	"""Rotate the shared secret and the openNDS FAS key together.

	The router keeps working until it is re-provisioned, which is why the ticket
	warns the operator to re-run the setup command right away.
	"""
	if not frappe.has_permission("Nas Device", "write", name):
		frappe.throw("You need write permission on this Nas Device.", frappe.PermissionError)

	doc = frappe.get_doc("Nas Device", name)
	doc.shared_secret = _random_key(24)
	doc.opennds_fas_key = _random_key(24)
	doc.save()

	return {
		"ok": True,
		"message": "Shared secret and FAS key rotated. Re-provision the router now.",
		"fas_key": doc.opennds_fas_key,
	}


@frappe.whitelist()
def check_router(name: str) -> dict:
	"""Status of one router, from what its agent last reported.

	Read-only: it never opens a connection to the router.
	"""
	if not frappe.has_permission("Nas Device", "read", name):
		frappe.throw("You need read permission on this Nas Device.", frappe.PermissionError)

	doc = frappe.get_doc("Nas Device", name)
	client_count = frappe.db.count("Hotspot Active Client", {"nas_device": name})

	return {
		"ok": True,
		"status": doc.status or "Unknown",
		"last_heartbeat": frappe.utils.format_datetime(doc.last_heartbeat) if doc.last_heartbeat else "",
		"agent_version": doc.agent_version or "",
		"last_provisioned_on": (
			frappe.utils.format_datetime(doc.last_provisioned_on) if doc.last_provisioned_on else ""
		),
		"client_count": client_count,
		"provision_result": (doc.provision_result or "").strip(),
	}

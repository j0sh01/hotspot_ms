# Copyright (c) 2026, Sydney Kibanga and contributors
# For license information, please see license.txt

import hashlib
import hmac
import ipaddress
import secrets
import string
from urllib.parse import quote, urlsplit

import frappe
from frappe.model.document import Document

from hotspot_ms import provision

# A router can never reach the address the web server uses to talk to itself.
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]"}


class NasDevice(Document):
	def validate(self):
		if not self.shared_secret:
			self.shared_secret = _random_key(24)
		if not (self.opennds_fas_key or "").strip():
			self.opennds_fas_key = _random_key(24)
		if not (self.lan_mode or "").strip():
			self.lan_mode = "Wi-Fi only"

		# Old records may still carry "10.10.0.1/22" in ip_address. Keep the
		# field a plain IP and move the prefix where the script reads it.
		address = (self.ip_address or "").strip()
		if "/" in address:
			ip, _, bits = address.partition("/")
			self.ip_address = ip.strip()
			if bits.strip().isdigit():
				self.lan_prefix = int(bits)
		self.lan_prefix = int(self.lan_prefix or 22)
		if not 8 <= self.lan_prefix <= 30:
			frappe.throw("LAN prefix must be between 8 and 30.")

		# The router's own address must be a usable host address: the network
		# and broadcast addresses of its own subnet cannot be assigned to the
		# bridge, and the gateway handed out over DHCP would be unreachable.
		try:
			network = ipaddress.ip_network(f"{self.ip_address}/{self.lan_prefix}", strict=False)
			host = ipaddress.ip_address(self.ip_address)
		except ValueError:
			frappe.throw(f"LAN IP must be an IPv4 address, not {self.ip_address!r}.")
		if host.version != 4:
			frappe.throw("LAN IP must be IPv4.")
		if host in (network.network_address, network.broadcast_address):
			first = next(network.hosts())
			frappe.throw(
				f"{self.ip_address} is the "
				f"{'network' if host == network.network_address else 'broadcast'} address "
				f"of /{self.lan_prefix}. Use a host address, for example {first}."
			)

		if not (self.dhcp_lease or "").strip():
			self.dhcp_lease = "2h"
		if not (self.wifi_country or "").strip():
			self.wifi_country = "TZ"
		if not (self.wifi_ssid or "").strip() or self.wifi_ssid == "portal_brand":
			# The SSID defaults to the portal brand, which is a setting, not a
			# constant - so it cannot be a static DocType default.
			self.wifi_ssid = (
				frappe.db.get_single_value("Hotspot Settings", "portal_brand") or ""
			).strip() or "Hotspot"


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

	portal_url = _router_reachable_url(doc)
	# localhost in the command means the router would fetch from itself, which
	# fails with a transport error that looks nothing like the real problem.
	warning = ""
	if (urlsplit(portal_url).hostname or "").lower() in LOOPBACK_HOSTS:
		warning = (
			f"portal_url is {portal_url}, which only resolves on the server itself. "
			"A router can never download from that address - set portal_url to the "
			"server's LAN address or its public https URL first."
		)

	token = provision.create_enrollment_token(doc.name)
	endpoint = (
		f"{portal_url}/api/method/"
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
	# Same download, but the script only prints its plan and changes nothing.
	dry_run_command = (
		f'wget -O {target} "{download_url}" '
		f"&& sha256sum {target} "
		f"&& sh {target} --dry-run"
	)

	return {
		"ok": True,
		"command": command,
		"pipe_command": pipe_command,
		"dry_run_command": dry_run_command,
		"script_path": target,
		"sha256": _script_sha256(name),
		"warning": warning,
		"expires_in_minutes": provision.enrollment_token_ttl_seconds() // 60,
		"secret_warning": "Anyone with this command can provision the router for the next 30 minutes. Do not paste it into chat.",
	}


@frappe.whitelist(allow_guest=True)
def download_provisioning_script(name: str, token: str | None = None, secret: str | None = None):
	"""Serve the setup script to a router.

	The supported path is a single-use enrollment token that expires after 30
	minutes. `secret` is the pre-token contract, kept working - and marked as
	deprecated - only so a router provisioned before the token existed can still
	be re-fetched. Rotating the shared secret retires that path, which is the
	reason the ticket says to re-provision right after rotating.
	"""
	if not frappe.db.exists("Nas Device", name):
		frappe.local.response["http_status_code"] = 404
		return "NAS Device Not Found"

	doc = frappe.get_doc("Nas Device", name)
	if not _get_doc_secret(doc):
		frappe.local.response["http_status_code"] = 409
		return "NAS Device has no shared secret configured"

	if token:
		authorized = provision.consume_enrollment_token(token, doc.name)
		deprecated = False
	elif secret:
		# Deprecated: a long-lived secret in a URL leaks through logs and shell
		# history. Kept for compatibility, never offered by the UI.
		authorized = hmac.compare_digest(secret, _get_doc_secret(doc))
		deprecated = authorized
	else:
		authorized = False
		deprecated = False

	if not authorized:
		_audit_download(name, ok=False)
		frappe.local.response["http_status_code"] = 403
		return "Unauthorized"

	_audit_download(name, ok=True, deprecated=deprecated)
	if deprecated:
		frappe.logger("hotspot_ms").warning(
			f"deprecated secret-based script download for {name}; "
			"re-provision from the Nas Device record to switch to enrollment tokens"
		)

	script = provision.render_router_setup_script(name).get("script", "")
	# Frappe has no "text" response type: setting one made build_response raise
	# KeyError, so every valid download ended in an HTTP 500 (after the
	# single-use token had already been burnt). "download" streams the body
	# from filecontent with the content type set here.
	frappe.local.response["filename"] = f"hotspot-setup-{frappe.scrub(name)}.sh"
	frappe.local.response["filecontent"] = script
	frappe.local.response["content_type"] = "text/plain"
	frappe.local.response["type"] = "download"


def _audit_download(name: str, ok: bool, deprecated: bool = False) -> None:
	"""Record who fetched a script; never record the token or the secret."""
	if not ok:
		content = "Provisioning script download rejected (invalid, expired or used token)"
	elif deprecated:
		content = "Provisioning script downloaded with the deprecated secret URL"
	else:
		content = "Provisioning script downloaded"
	try:
		frappe.get_doc(
			{
				"doctype": "Comment",
				"comment_type": "Info",
				"reference_doctype": "Nas Device",
				"reference_name": name,
				"content": content,
			}
		).insert(ignore_permissions=True)
	except Exception:
		frappe.logger("hotspot_ms").info(
			f"provisioning download for {name} ok={ok} deprecated={deprecated} "
			f"by {frappe.session.user}"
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

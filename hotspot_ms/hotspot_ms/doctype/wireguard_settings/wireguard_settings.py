# Copyright (c) 2026, Sydney Kibanga and contributors
# For license information, please see license.txt

from ipaddress import ip_network

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint


class WireGuardSettings(Document):
	def validate(self):
		if self.enabled:
			endpoint = (self.server_endpoint or "").strip()
			host, _, port = endpoint.rpartition(":")
			if not host or not port.isdigit():
				frappe.throw(
					_("Server Endpoint must be host:port, for example vps.example.com:51820.")
				)
			if not (self.server_public_key or "").strip():
				frappe.throw(_("Server Public Key is required when the tunnel is enabled."))

		prefix = cint(self.tunnel_prefix) or 24
		if not 8 <= prefix <= 30:
			frappe.throw(_("Tunnel Prefix must be between 8 and 30."))

		keepalive = cint(self.keepalive) or 25
		if not 1 <= keepalive <= 3600:
			frappe.throw(_("Persistent Keepalive must be between 1 and 3600 seconds."))

		allowed = (self.allowed_ips or "").strip()
		if allowed:
			try:
				ip_network(allowed, strict=False)
			except ValueError:
				frappe.throw(_("Allowed IPs must be a network, for example 10.66.0.0/24."))

# Copyright (c) 2026, Sydney Kibanga and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class HotspotPlan(Document):
	def validate(self):
		# Free access shows exactly one sponsor ad, at the start of the session.
		# The mid-session and end-of-session gates are not offered on free plans,
		# so keep saved plans consistent with what the portal enforces.
		if self.is_free:
			self.ad_gate_mid = 0
			self.ad_gate_end = 0

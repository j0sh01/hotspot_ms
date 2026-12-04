# Copyright (c) 2026, Sydney Kibanga and contributors
# For license information, please see license.txt

from __future__ import annotations

import secrets
import string

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt

VOUCHER_SUFFIX_LENGTH = 8
PORTAL_CODE_MAX_LENGTH = 24
MAX_PREFIX_LENGTH = PORTAL_CODE_MAX_LENGTH - VOUCHER_SUFFIX_LENGTH - 1


class VoucherBatch(Document):
	def validate(self):
		code = (self.batch_code or "").strip()
		# Voucher codes are <prefix>-XXXXXXXX, and the portal input accepts 24
		# characters, so the prefix itself may not exceed 15.
		if len(code) > MAX_PREFIX_LENGTH:
			frappe.throw(
				_(
					"Batch Code must be {0} characters or fewer so voucher codes "
					"(PREFIX-XXXXXXXX) fit the 24-character portal input."
				).format(MAX_PREFIX_LENGTH)
			)

	def generate_vouchers(self) -> int:
		if not self.plan:
			frappe.throw(_("Please select a Plan before generating vouchers."))

		remaining = (self.quantity or 0) - (self.generated_count or 0)
		if remaining <= 0:
			frappe.throw(_("All vouchers for this batch are already generated."))

		plan = frappe.get_doc("Hotspot Plan", self.plan)
		expires_on = _batch_expiry_datetime(self.expires_on)
		prefix = (self.batch_code or "HS").replace(" ", "").upper()
		created = 0

		if len(prefix) > MAX_PREFIX_LENGTH:
			frappe.throw(
				_(
					"Batch Code '{0}' is too long: voucher codes would exceed the "
					"24-character portal input. Shorten it to {1} characters."
				).format(prefix, MAX_PREFIX_LENGTH)
			)

		for _ in range(remaining):
			voucher_code = _build_unique_voucher_code(prefix)
			doc = frappe.new_doc("Hotspot Voucher")
			doc.voucher_code = voucher_code
			doc.status = "New"
			doc.plan = self.plan
			doc.batch = self.name
			doc.expires_on = expires_on
			if flt(plan.data_limit_mb) > 0:
				doc.data_limit_mb = plan.data_limit_mb
			doc.insert(ignore_permissions=True)
			created += 1

		self.generated_count = (self.generated_count or 0) + created
		self.status = "Generated" if self.generated_count > 0 else self.status
		self.save(ignore_permissions=True)
		frappe.db.commit()
		return created


def _batch_expiry_datetime(value):
	"""A Voucher Batch hard end date is a date; vouchers stay usable through the
	end of that day, so the copied value is 23:59:59, never midnight."""
	if not value:
		return None
	from frappe.utils import get_datetime

	expiry = get_datetime(value)
	return expiry.replace(hour=23, minute=59, second=59, microsecond=0)


def _build_unique_voucher_code(prefix: str) -> str:
	alphabet = string.ascii_uppercase + string.digits
	for _ in range(20):
		suffix = "".join(secrets.choice(alphabet) for _ in range(VOUCHER_SUFFIX_LENGTH))
		code = f"{prefix}-{suffix}"
		if not frappe.db.exists("Hotspot Voucher", {"voucher_code": code}):
			return code

	frappe.throw(_("Unable to generate a unique voucher code. Please retry."))


@frappe.whitelist()
def generate_vouchers_for_batch(batch: str) -> dict:
	doc = frappe.get_doc("Voucher Batch", batch)
	count = doc.generate_vouchers()
	return {"ok": True, "created": count, "batch": doc.name}

import frappe
from frappe.utils import cint


def execute():
	"""Free plans grant one session per device per day by default.

	A plan that was already configured for several daily slices keeps working
	only if an administrator raises the number again; the default is now 1 so a
	guest cannot come back for a second free session.
	"""
	for plan in frappe.get_all("Hotspot Plan", filters={"is_free": 1}, pluck="name"):
		if cint(frappe.db.get_value("Hotspot Plan", plan, "max_slices_per_day")) != 1:
			frappe.db.set_value(
				"Hotspot Plan", plan, "max_slices_per_day", 1, update_modified=False
			)

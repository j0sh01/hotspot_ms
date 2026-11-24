import frappe

from hotspot_ms.api.portal import get_opennds_captive_context
from hotspot_ms.branding import get_portal_branding


def get_context(context):
	lang = frappe.request.cookies.get("lang") or "sw"
	frappe.local.lang = lang
	context.lang = lang

	context.no_cache = 1
	context.active_page = "login"
	context.current_year = frappe.utils.now_datetime().year
	context.captive = get_opennds_captive_context(frappe.form_dict)
	context.captive_json = frappe.as_json(context.captive or {})
	context.update(get_portal_branding())
	try:
		_hotspot_settings = frappe.get_single("Hotspot Settings")
		context.voucher_only_mode = bool(_hotspot_settings.voucher_only_mode)
		context.customer_support_number = _hotspot_settings.customer_support_number or ""
	except Exception:
		context.voucher_only_mode = False
		context.customer_support_number = ""

	# tel: links need digits only; keep a leading + for international numbers.
	_tel = "".join(ch for ch in context.customer_support_number if ch.isdigit() or ch == "+")
	context.customer_support_tel = _tel

	context.title = context.portal_login_title
	return context

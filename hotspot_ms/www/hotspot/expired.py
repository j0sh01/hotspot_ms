import frappe

from hotspot_ms.api.portal import get_pending_free_gate
from hotspot_ms.branding import get_portal_branding


def get_context(context):
	lang = frappe.request.cookies.get("lang") or "sw"
	frappe.local.lang = lang
	context.lang = lang

	context.no_cache = 1
	context.update(get_portal_branding())
	context.title = f"Session Ended | {context.portal_brand}"
	context.active_page = "expired"
	context.current_year = frappe.utils.now_datetime().year

	voucher_code = (frappe.form_dict.get("voucher_code") or "").strip()
	session_id = (frappe.form_dict.get("session_id") or "").strip()

	gate = {}
	try:
		gate = get_pending_free_gate(
			session_id=session_id or None,
			voucher_code=voucher_code or None,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Could not resolve end ad gate")

	context.end_gate_required = bool(
		gate.get("pending") and gate.get("gate_stage") == "end"
	)
	context.end_gate_voucher = gate.get("voucher_code") or voucher_code
	context.end_gate_session = gate.get("session_id") or session_id
	return context

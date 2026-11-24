"""PesaPal API 3.0 integration for Hotspot MS.

Endpoints exposed (mirroring the Snippe integration surface):

- ``get_pesapal_settings``                 – safe settings snapshot (logged in)
- ``create_pesapal_payment``               – SubmitOrderRequest (guest, idempotent)
- ``sync_pesapal_payment_status``          – GetTransactionStatus for one payment_ref
- ``pesapal_ipn``                          – IPN receiver (guest, GET or POST)
- ``pesapal_callback``                     – browser redirect target (guest)
- ``register_pesapal_ipn``                 – IPN URL registration (logged in)
- ``get_pesapal_ipn_list``                 – list registered IPNs (logged in)
- ``poll_pending_payments``                – scheduler worker for missed IPNs

Docs: https://developer.pesapal.com/ (PesaPal API 3.0, REST + JSON)
"""

from __future__ import annotations

import hashlib
import json
import secrets
from typing import Any
from urllib.parse import quote

import frappe
import requests
from frappe.utils import add_to_date, cint, flt, get_url, now_datetime

from hotspot_ms.api import idempotency

PESAPAL_SANDBOX_URL = "https://cybqa.pesapal.com/pesapalv3"
PESAPAL_LIVE_URL = "https://pay.pesapal.com/v3"

TOKEN_CACHE_TTL = 240  # PesaPal bearer tokens last 5 minutes; refresh a minute early.
DEFAULT_COUNTRY_CODE = "TZ"
DESCRIPTION_MAX_LEN = 100
PENDING_RETENTION_HOURS = 24


def _ok(message: str, **data: Any) -> dict[str, Any]:
	result = {"ok": True, "message": message}
	result.update(data)
	return result


def _err(message: str, code: str = "ERROR", http_status: int = 400) -> dict[str, Any]:
	frappe.local.response["http_status_code"] = http_status
	return {"ok": False, "code": code, "message": message}


def _get_settings(require_enabled: bool = True, require_credentials: bool = True):
	settings = frappe.get_single("PesaPal Settings")
	if require_enabled and not cint(settings.enabled):
		return None, _err("PesaPal integration is disabled", "PESAPAL_DISABLED", 503)

	consumer_key = (settings.get_password("consumer_key", raise_exception=False) or "").strip()
	consumer_secret = (settings.get_password("consumer_secret", raise_exception=False) or "").strip()
	if require_credentials and not (consumer_key and consumer_secret):
		return None, _err("PesaPal consumer key/secret are not configured", "PESAPAL_CREDENTIALS_MISSING", 500)

	base_url = (settings.base_url or PESAPAL_SANDBOX_URL).strip().rstrip("/")
	if not base_url.startswith("http"):
		base_url = f"https://{base_url}"
	timeout = max(5, min(cint(settings.request_timeout) or 30, 120))
	default_currency = (settings.default_currency or "TZS").strip().upper()

	return {
		"doc": settings,
		"consumer_key": consumer_key,
		"consumer_secret": consumer_secret,
		"base_url": base_url,
		"timeout": timeout,
		"default_currency": default_currency,
		"ipn_id": (settings.ipn_id or "").strip(),
		"ipn_notification_type": (settings.ipn_notification_type or "GET").strip().upper(),
		"auto_issue_voucher": cint(settings.auto_issue_voucher),
	}, None


def _token_cache_key(settings: dict[str, Any]) -> str:
	scope = f"{settings['base_url']}::{settings['consumer_key']}"
	return f"pesapal_token::{hashlib.sha1(scope.encode('utf-8')).hexdigest()}"


def _request_pesapal_token(settings: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
	url = f"{settings['base_url']}/api/Auth/RequestToken"
	try:
		response = requests.post(
			url,
			headers={"Accept": "application/json", "Content-Type": "application/json"},
			json={"consumer_key": settings["consumer_key"], "consumer_secret": settings["consumer_secret"]},
			timeout=settings["timeout"],
		)
	except requests.RequestException as exc:
		return None, _err(f"PesaPal token request failed: {exc}", "PESAPAL_REQUEST_FAILED", 502)

	try:
		body = response.json()
	except ValueError:
		body = {"message": response.text}

	if response.status_code >= 400 or body.get("error"):
		return None, _err(
			(body.get("error") or {}).get("message") or body.get("message") or "PesaPal token request failed",
			"PESAPAL_AUTH_ERROR",
			502,
		)

	token = (body.get("token") or "").strip()
	if not token:
		return None, _err("PesaPal did not return an access token", "PESAPAL_AUTH_ERROR", 502)

	frappe.cache().set_value(_token_cache_key(settings), token, expires_in_sec=TOKEN_CACHE_TTL)
	return token, None


def _pesapal_request(
	settings: dict[str, Any],
	method: str,
	path: str,
	*,
	payload: dict[str, Any] | None = None,
	auth: bool = True,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
	token = None
	if auth:
		token = frappe.cache().get_value(_token_cache_key(settings))
		if not token:
			token, token_error = _request_pesapal_token(settings)
			if token_error:
				return None, token_error

	headers = {"Accept": "application/json", "Content-Type": "application/json"}
	if token:
		headers["Authorization"] = f"Bearer {token}"

	url = f"{settings['base_url']}{path}"
	try:
		response = requests.request(
			method=method.upper(),
			url=url,
			headers=headers,
			json=payload,
			timeout=settings["timeout"],
		)
	except requests.RequestException as exc:
		return None, _err(f"PesaPal request failed: {exc}", "PESAPAL_REQUEST_FAILED", 502)

	try:
		body = response.json()
	except ValueError:
		body = {"message": response.text}

	# Expired / invalid token: clear the cache and retry a single time.
	if response.status_code == 401 and response.text and "expired" in response.text.lower():
		frappe.cache().delete_value(_token_cache_key(settings))
		return _pesapal_request(settings, method, path, payload=payload, auth=False)

	if response.status_code >= 400 or (isinstance(body, dict) and body.get("error")):
		error_object = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else {}
		frappe.local.response["http_status_code"] = response.status_code or 400
		return None, {
			"ok": False,
			"code": "PESAPAL_API_ERROR",
			"message": error_object.get("message") or (body.get("message") if isinstance(body, dict) else None) or "PesaPal API returned an error",
			"pesapal_response": body,
			"http_status": response.status_code,
		}

	return body, None


def _new_payment_ref() -> str:
	# Allowed characters per PesaPal merchant reference rules: alphanumeric, -, _, ., :
	return f"PP-{secrets.token_hex(6).upper()}"


def _safe_json_text(data: Any) -> str:
	try:
		return json.dumps(data, ensure_ascii=True, separators=(",", ":"))
	except Exception:
		return str(data)


def _parse_metadata(metadata_json: str | None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
	if not metadata_json:
		return {}, None

	try:
		incoming = json.loads(metadata_json)
	except json.JSONDecodeError:
		return None, _err("metadata_json must be valid JSON object", "INVALID_METADATA")

	if not isinstance(incoming, dict):
		return None, _err("metadata_json must be a JSON object", "INVALID_METADATA")

	return incoming, None


def _issue_voucher(plan_name: str, customer: str | None = None):
	from hotspot_ms.api.portal import generate_unique_voucher_code

	plan = frappe.get_doc("Hotspot Plan", plan_name)
	voucher = frappe.new_doc("Hotspot Voucher")
	voucher.voucher_code = generate_unique_voucher_code(7)
	voucher.status = "New"
	voucher.plan = plan.name
	if flt(plan.data_limit_mb) > 0:
		voucher.data_limit_mb = flt(plan.data_limit_mb)
	if customer:
		voucher.customer = customer
	voucher.insert(ignore_permissions=True)
	return voucher


def _get_transaction_by_reference(*, payment_ref: str | None = None, tracking_id: str | None = None) -> str | None:
	if payment_ref:
		name = frappe.db.get_value("Payment Transaction", {"payment_ref": payment_ref}, "name")
		if name:
			return name
	if tracking_id:
		name = frappe.db.get_value("Payment Transaction", {"external_id": tracking_id}, "name")
		if name:
			return name
	return None


def _fetch_status_body(settings: dict[str, Any], tracking_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
	body, error = _pesapal_request(
		settings,
		"GET",
		f"/api/Transactions/GetTransactionStatus?orderTrackingId={quote(tracking_id)}",
	)
	return body, error


def _load_transaction_metadata(tx) -> dict[str, Any]:
	try:
		parsed = json.loads(tx.get("metadata_json") or "")
		return parsed if isinstance(parsed, dict) else {}
	except (TypeError, ValueError):
		return {}


def _auto_activate_and_get_redirect(tx) -> tuple[bool, str | None]:
	"""Activate the paid voucher and return the openNDS logon URL.

	Returning the customer's browser to that URL is what actually authenticates
	the device at the router, so internet opens the instant they land on it.
	Idempotent: activate_paid_access re-runs safely on already-active payments.
	"""
	metadata = _load_transaction_metadata(tx)
	if not (metadata.get("mac_address") or "").strip():
		return False, None

	try:
		from hotspot_ms.api.portal import activate_paid_access

		activate_result = activate_paid_access(
			payment_ref=tx.get("payment_ref"),
			mac_address=(metadata.get("mac_address") or "").strip(),
			ip_address=(metadata.get("ip_address") or "").strip() or None,
			nas_device=(metadata.get("nas_device") or "").strip() or None,
			tok=(metadata.get("tok") or "").strip() or None,
			redir=(metadata.get("redir") or "").strip() or None,
			authaction=(metadata.get("authaction") or "").strip() or None,
			fas=(metadata.get("fas") or "").strip() or None,
			gatewayaddress=(metadata.get("gatewayaddress") or "").strip() or None,
			gatewayport=(metadata.get("gatewayport") or "").strip() or None,
			authdir=(metadata.get("authdir") or "").strip() or None,
			hid=(metadata.get("hid") or "").strip() or None,
			device_token=(metadata.get("device_token") or "").strip() or None,
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Auto-activate after PesaPal payment failed")
		return False, None

	if activate_result.get("ok"):
		return True, (activate_result.get("redirect_url") or "").strip() or None
	return False, None


def _apply_pesapal_status(tx, status_body: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
	"""Update a Payment Transaction from a GetTransactionStatus response.

	Idempotent: re-processing an already-successful transaction can never issue
	a second voucher or re-activate access.
	"""
	status_code = cint(status_body.get("status_code"))
	mapped_status = {0: "Pending", 1: "Successful", 2: "Failed", 3: "Cancelled"}.get(status_code, tx.status or "Pending")

	if tx.status == "Successful":
		return {"processed": False, "status": tx.status, "voucher": tx.voucher, "auto_activated": False}

	tx.status = mapped_status
	tx.provider_response_code = str(status_code)
	tx.provider_response_message = (
		status_body.get("description")
		or status_body.get("payment_status_description")
		or status_body.get("message")
		or tx.provider_response_message
	)
	tx.notes = _safe_json_text(status_body)
	if mapped_status == "Successful":
		tx.completed_on = tx.completed_on or now_datetime()

	voucher = None
	auto_activated = False
	grant_redirect_url = None

	if mapped_status == "Successful":
		if not tx.voucher and settings["auto_issue_voucher"] and tx.plan:
			voucher = _issue_voucher(tx.plan, customer=tx.customer)
			tx.voucher = voucher.name

		# Auto-activate: connect the device even if the user closed the browser.
		if tx.voucher:
			auto_activated, grant_redirect_url = _auto_activate_and_get_redirect(tx)

	tx.save(ignore_permissions=True)
	return {
		"processed": True,
		"status": tx.status,
		"voucher": tx.voucher,
		"auto_activated": auto_activated,
		"redirect_url": grant_redirect_url,
	}


def _confirm_transaction(
	settings: dict[str, Any], tx_name: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
	tx = frappe.get_doc("Payment Transaction", tx_name)
	if not (tx.external_id or "").strip():
		return None, _err(
			"Payment transaction has no PesaPal order tracking id yet", "MISSING_TRACKING_ID", 400
		)

	status_body, error = _fetch_status_body(settings, tx.external_id.strip())
	if error:
		return None, error

	result = _apply_pesapal_status(tx, status_body or {}, settings)
	frappe.db.commit()
	return result, None


def _register_ipn_internal(settings: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
	doc = settings["doc"]
	ipn_url = (doc.ipn_url or "").strip() or f"{get_url()}/api/method/hotspot_ms.api.pesapal.pesapal_ipn"
	body, error = _pesapal_request(
		settings,
		"POST",
		"/api/URLSetup/RegisterIPN",
		payload={"url": ipn_url, "ipn_notification_type": settings["ipn_notification_type"]},
	)
	if error:
		return None, error

	ipn_id = (body or {}).get("ipn_id")
	if not ipn_id:
		return None, _err(
			"PesaPal did not return an ipn_id", "PESAPAL_IPN_REGISTER_FAILED", 502
		)

	if doc.ipn_id != ipn_id:
		doc.ipn_id = ipn_id
		doc.save(ignore_permissions=True)
		frappe.db.commit()
		frappe.clear_document_cache("PesaPal Settings")

	return ipn_id, None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


@frappe.whitelist()
def get_pesapal_settings() -> dict[str, Any]:
	settings, error = _get_settings(require_enabled=False, require_credentials=False)
	if error:
		return error

	doc = settings["doc"]
	return _ok(
		"PesaPal settings loaded",
		settings={
			"enabled": cint(doc.enabled),
			"environment": doc.environment,
			"base_url": settings["base_url"],
			"default_currency": settings["default_currency"],
			"ipn_id": settings["ipn_id"],
			"ipn_notification_type": settings["ipn_notification_type"],
			"callback_url": doc.callback_url or "",
			"cancellation_url": doc.cancellation_url or "",
			"auto_issue_voucher": 1 if settings["auto_issue_voucher"] else 0,
		},
	)


@frappe.whitelist()
def register_pesapal_ipn() -> dict[str, Any]:
	settings, error = _get_settings(require_enabled=True, require_credentials=True)
	if error:
		return error

	ipn_id, register_error = _register_ipn_internal(settings)
	if register_error:
		return register_error

	return _ok(
		"IPN registered with PesaPal",
		ipn_id=ipn_id,
		ipn_url=settings["doc"].ipn_url or f"{get_url()}/api/method/hotspot_ms.api.pesapal.pesapal_ipn",
	)


@frappe.whitelist()
def get_pesapal_ipn_list() -> dict[str, Any]:
	settings, error = _get_settings(require_enabled=True, require_credentials=True)
	if error:
		return error

	body, request_error = _pesapal_request(settings, "GET", "/api/URLSetup/GetIpnList")
	if request_error:
		return request_error

	return _ok("Registered IPN URLs fetched", ipn_list=body if isinstance(body, list) else [])


def _check_voucher_only() -> None:
	"""Refuse to start a payment when the portal runs in voucher-only mode."""
	from hotspot_ms.api.portal import _check_voucher_only_mode

	_check_voucher_only_mode()


@frappe.whitelist(allow_guest=True)
def create_pesapal_payment(
	plan: str,
	phone_number: str | None = None,
	email: str | None = None,
	first_name: str | None = None,
	last_name: str | None = None,
	customer: str | None = None,
	country: str | None = None,
	city: str | None = None,
	address: str | None = None,
	callback_url: str | None = None,
	cancellation_url: str | None = None,
	description: str | None = None,
	customer_name: str | None = None,
	metadata_json: str | None = None,
	idempotency_key: str | None = None,
) -> dict[str, Any]:
	"""Create a PesaPal order for a hotspot plan and return the payment redirect URL.

	Idempotent: repeating a call with the same ``idempotency_key`` (or letwwing the
	first attempt time out and retrying) never creates a second PesaPal order —
	the stored response is replayed instead.
	"""
	_check_voucher_only()

	settings, error = _get_settings(require_enabled=True, require_credentials=True)
	if error:
		return error

	plan_doc = frappe.get_doc("Hotspot Plan", plan)
	if not cint(plan_doc.enabled):
		return _err("Selected plan is disabled", "PLAN_DISABLED")
	if flt(plan_doc.price) <= 0:
		return _err("Plan price must be greater than zero", "INVALID_PLAN_PRICE")

	phone_number = (phone_number or "").strip()
	email = (email or "").strip()
	if not phone_number and not email:
		return _err("At least one of phone_number or email is required", "MISSING_CONTACT")

	amount = flt(plan_doc.price)
	currency = (plan_doc.currency or settings["default_currency"] or "TZS").strip().upper()
	description = ((description or plan_doc.plan_name or plan_doc.name) or "")[:DESCRIPTION_MAX_LEN]

	metadata, metadata_error = _parse_metadata(metadata_json)
	if metadata_error:
		return metadata_error
	metadata = metadata or {}
	if customer:
		metadata.setdefault("customer", customer)

	idempotency_key = (idempotency_key or f"pesa-{secrets.token_hex(8)}").strip()
	fingerprint = idempotency.canonical_fingerprint(
		{
			"endpoint": "create_pesapal_payment",
			"plan": plan_doc.name,
			"amount": amount,
			"currency": currency,
			"phone_number": phone_number,
			"email": email,
			"description": description,
		}
	)

	# Layer 1: replay an existing pending/successful PesaPal transaction for this key
	# (covers client retries after the first attempt already created the order).
	existing = frappe.get_value(
		"Payment Transaction",
		{"idempotency_key": idempotency_key, "provider": "PesaPal"},
		["name", "payment_ref", "status", "checkout_url", "external_id"],
		as_dict=True,
	)
	if existing and (existing.get("status") or "").strip() == "Pending" and (existing.get("checkout_url") or "").strip():
		return _ok(
			"Payment already in progress",
			payment_ref=existing.payment_ref,
			transaction=existing.name,
			redirect_url=existing.checkout_url,
			order_tracking_id=existing.external_id,
			replayed=True,
		)

	# Layer 2: canonical idempotency store.
	record, replay_or_error = idempotency.request_begin(
		idempotency_key, endpoint="create_pesapal_payment", fingerprint=fingerprint
	)
	if replay_or_error:
		if replay_or_error.get("replayed"):
			stored = replay_or_error.get("response") or {}
			stored = stored if isinstance(stored, dict) else {}
			return {**stored, "ok": stored.get("ok", True), "replayed": True}
		return _err(replay_or_error.get("message") or "Idempotency conflict", replay_or_error.get("code", "IDEMPOTENCY_ERROR"))

	# Resolve checkout URLs. Default callback is our own status-sync endpoint.
	resolved_callback = (callback_url or settings["doc"].callback_url or "").strip() or (
		f"{get_url()}/api/method/hotspot_ms.api.pesapal.pesapal_callback"
	)
	resolved_callback = resolved_callback.strip()
	resolved_cancellation = (cancellation_url or settings["doc"].cancellation_url or "").strip()

	# notification_id is mandatory for SubmitOrderRequest. Auto-register the
	# configured IPN URL once if the settings do not hold an ipn_id yet.
	notification_id = settings["ipn_id"]
	if not notification_id:
		notification_id, ipn_error = _register_ipn_internal(settings)
		if ipn_error:
			return _err(
				"An IPN must be registered before creating a payment: "
				+ str(ipn_error.get("message") or "IPN registration failed"),
				"PESAPAL_IPN_MISSING",
				500,
			)
		settings["ipn_id"] = notification_id

	# Merchant reference must be unique per order; charset must fit PesaPal rules.
	payment_ref = _new_payment_ref()
	metadata["payment_ref"] = payment_ref

	country_code = ((country or DEFAULT_COUNTRY_CODE) or "").strip().upper()[:2]
	first_name_value = (first_name or "").strip() or "Hotspot"
	last_name_value = (last_name or "").strip() or "Customer"
	if customer_name and not (first_name and last_name):
		parts = customer_name.strip().split()
		if parts:
			first_name_value = parts[0]
			last_name_value = " ".join(parts[1:]) or last_name_value

	order_payload: dict[str, Any] = {
		"id": payment_ref,
		"currency": currency,
		"amount": amount,
		"description": description,
		"callback_url": resolved_callback,
		"notification_id": notification_id,
		"billing_address": {
			"phone_number": phone_number or None,
			"email_address": email or None,
			"country_code": country_code,
			"first_name": first_name_value,
			"last_name": last_name_value,
			"line_1": (address or "").strip(),
			"city": (city or "").strip(),
		},
	}
	if resolved_cancellation:
		order_payload["cancellation_url"] = resolved_cancellation

	tx = frappe.new_doc("Payment Transaction")
	tx.payment_ref = payment_ref
	tx.status = "Pending"
	tx.plan = plan_doc.name
	tx.amount = amount
	tx.currency = currency
	tx.customer = customer
	tx.provider = "PesaPal"
	tx.payment_type = "pesapal"
	tx.idempotency_key = idempotency_key
	tx.metadata_json = _safe_json_text(metadata)
	tx.provider_response_message = "Creating PesaPal order..."
	tx.insert(ignore_permissions=True)
	frappe.db.commit()

	idempotency.mark_payment_ref(record, payment_ref)

	body, request_error = _pesapal_request(
		settings,
		"POST",
		"/api/Transactions/SubmitOrderRequest",
		payload=order_payload,
	)
	if request_error:
		tx.status = "Failed"
		tx.provider_response_message = request_error.get("message") or "PesaPal order request failed"
		tx.notes = _safe_json_text(request_error)
		tx.save(ignore_permissions=True)
		frappe.db.commit()
		idempotency.request_fail(record, request_error, payment_ref=payment_ref)
		return request_error

	order_tracking_id = (body or {}).get("order_tracking_id") or ""
	redirect_url = (body or {}).get("redirect_url") or ""
	if not order_tracking_id or not redirect_url:
		failure = _err(
			"PesaPal did not return an order tracking id / redirect URL",
			"PESAPAL_ORDER_INCOMPLETE",
			502,
		)
		tx.status = "Failed"
		tx.provider_response_message = failure["message"]
		tx.notes = _safe_json_text(body)
		tx.save(ignore_permissions=True)
		frappe.db.commit()
		idempotency.request_fail(record, failure, payment_ref=payment_ref)
		return failure

	tx.status = "Pending"
	tx.external_id = order_tracking_id
	tx.checkout_url = redirect_url
	tx.provider_response_code = str((body or {}).get("status") or "")
	tx.provider_response_message = "Awaiting payment on PesaPal checkout"
	tx.notes = _safe_json_text(body)
	tx.save(ignore_permissions=True)
	frappe.db.commit()

	response = _ok(
		"PesaPal order created",
		payment_ref=payment_ref,
		transaction=tx.name,
		redirect_url=redirect_url,
		order_tracking_id=order_tracking_id,
		replayed=False,
		pesapal=body,
	)
	idempotency.request_complete(record, response, payment_ref=payment_ref)
	return response


@frappe.whitelist()
def sync_pesapal_payment_status(payment_ref: str) -> dict[str, Any]:
	settings, error = _get_settings(require_enabled=True, require_credentials=True)
	if error:
		return error

	tx_name = frappe.db.get_value(
		"Payment Transaction", {"payment_ref": payment_ref, "provider": "PesaPal"}, "name"
	)
	if not tx_name:
		return _err("Payment transaction not found", "PAYMENT_NOT_FOUND", 404)

	result, confirm_error = _confirm_transaction(settings, tx_name)
	if confirm_error:
		return confirm_error

	tx = frappe.get_value(
		"Payment Transaction", tx_name, ["payment_ref", "status", "voucher"], as_dict=True
	)
	return _ok("Payment status synced", payment_ref=tx.payment_ref, status=tx.status, voucher=tx.voucher, result=result)


@frappe.whitelist(allow_guest=True)
def check_pesapal_payment(payment_ref: str) -> dict[str, Any]:
	"""Poll one PesaPal payment without leaving the portal.

	The portal uses this after the guest enters a phone number so payment can be
	confirmed in the background. PesaPal's hosted checkout still has to be
	completed by the payer; the response includes ``checkout_url`` so the
	portal can offer that as a fallback instead of navigating away immediately.
	"""
	payment_ref = (payment_ref or "").strip()
	if not payment_ref:
		return _err("payment_ref is required", "MISSING_PAYMENT_REF")

	settings, error = _get_settings(require_enabled=True, require_credentials=True)
	if error:
		return error

	tx_name = frappe.db.get_value(
		"Payment Transaction", {"payment_ref": payment_ref, "provider": "PesaPal"}, "name"
	)
	if not tx_name:
		return _err("Payment transaction not found", "PAYMENT_NOT_FOUND", 404)

	tx_before = frappe.get_value(
		"Payment Transaction",
		tx_name,
		["status", "checkout_url", "voucher", "external_id"],
		as_dict=True,
	)
	if (tx_before.status or "") in {"Failed", "Cancelled", "Successful"}:
		return _ok(
			"Payment status fetched",
			payment_ref=payment_ref,
			status=tx_before.status,
			voucher=tx_before.voucher,
			checkout_url=tx_before.checkout_url or "",
			confirmed=(tx_before.status == "Successful"),
		)

	result, confirm_error = _confirm_transaction(settings, tx_name)
	tx = frappe.get_value(
		"Payment Transaction",
		tx_name,
		["status", "checkout_url", "voucher"],
		as_dict=True,
	)
	return _ok(
		"Payment status fetched",
		payment_ref=payment_ref,
		status=(tx.status if tx else "Pending"),
		voucher=(tx.voucher if tx else None),
		checkout_url=(tx.checkout_url if tx else "") or "",
		confirmed=bool(tx and tx.status == "Successful"),
		error=(confirm_error.get("message") if confirm_error else None),
		result=result,
	)


def _handle_pesapal_notification(
	*, payment_ref: str | None = None, tracking_id: str | None = None
) -> dict[str, Any] | None:
	"""Shared IPN/callback processing. Looks up the transaction and confirms it."""
	settings, error = _get_settings(require_enabled=False, require_credentials=False)
	if error:
		return error

	if not payment_ref and not tracking_id:
		return _err("OrderTrackingId or OrderMerchantReference is required", "MISSING_ORDER_REFERENCE")

	tx_name = _get_transaction_by_reference(payment_ref=payment_ref, tracking_id=tracking_id)
	if not tx_name:
		return _ok(
			"Notification received but transaction not found",
			payment_ref=payment_ref,
			order_tracking_id=tracking_id,
		)

	result, confirm_error = _confirm_transaction(settings, tx_name)
	if confirm_error:
		return _ok("Notification received but status could not be confirmed", error=confirm_error)

	tx = frappe.get_value("Payment Transaction", tx_name, ["payment_ref", "status"], as_dict=True)
	return _ok(
		"Payment status confirmed",
		payment_ref=tx.payment_ref,
		status=tx.status,
		processed=result.get("processed") if result else False,
		redirect_url=(result or {}).get("redirect_url") or "",
	)


@frappe.whitelist(allow_guest=True)
def pesapal_ipn() -> dict[str, Any]:
	"""IPN receiver. PesaPal may call this as GET or POST; it carries no status.

	Responds with the exact JSON shape PesaPal expects.
	"""
	params: dict[str, Any] = dict(frappe.form_dict or {})
	if not params.get("OrderTrackingId") and frappe.request:
		try:
			raw_body = frappe.request.get_data(as_text=True) or ""
			if raw_body:
				parsed = json.loads(raw_body)
				if isinstance(parsed, dict):
					params.update(parsed)
		except json.JSONDecodeError:
			return {"orderNotificationType": "IPNCHANGE", "orderTrackingId": "", "orderMerchantReference": "", "status": 500}

	tracking_id = (params.get("OrderTrackingId") or "").strip()
	merchant_reference = (params.get("OrderMerchantReference") or "").strip()
	order_notification_type = (params.get("OrderNotificationType") or "IPNCHANGE").strip()

	result = _handle_pesapal_notification(payment_ref=merchant_reference, tracking_id=tracking_id)

	status_code = 200 if result and result.get("ok") else 500
	return {
		"orderNotificationType": order_notification_type,
		"orderTrackingId": tracking_id,
		"orderMerchantReference": merchant_reference,
		"status": status_code,
	}


@frappe.whitelist(allow_guest=True)
def pesapal_callback():
	"""Callback target. PesaPal redirects the customer's browser here after payment.

	Confirms the status server-side, then forwards the customer straight to the
	openNDS logon URL so their internet opens instantly (per PesaPal docs the
	callback must render/redirect, not return JSON). Query params:
	OrderTrackingId, OrderMerchantReference, OrderNotificationType.
	"""
	params = dict(frappe.form_dict or {})
	tracking_id = (params.get("OrderTrackingId") or "").strip()
	merchant_reference = (params.get("OrderMerchantReference") or "").strip()

	result = _handle_pesapal_notification(payment_ref=merchant_reference, tracking_id=tracking_id)

	payment_ref = (result or {}).get("payment_ref") or merchant_reference or ""
	if not payment_ref:
		frappe.local.response["type"] = "redirect"
		frappe.local.response["location"] = f"{get_url()}/hotspot/login"
		return

	status = (result or {}).get("status") or ""
	grant_url = (result or {}).get("redirect_url") or ""

	# IPN may have processed first and skipped activation. Re-run it here — it is
	# idempotent — and follow the returned openNDS logon URL when present.
	if status == "Successful" and not grant_url:
		tx = frappe.get_value(
			"Payment Transaction",
			{"payment_ref": payment_ref},
			["payment_ref", "voucher", "metadata_json"],
			as_dict=True,
		)
		if tx and tx.get("voucher"):
			_, grant_url = _auto_activate_and_get_redirect(tx)

	frappe.local.response["type"] = "redirect"
	frappe.local.response["location"] = grant_url or (
		f"{get_url()}/hotspot/status?payment_ref={quote(payment_ref)}&status={quote(status)}"
	)
	return None


def poll_pending_payments(limit: int = 50) -> dict[str, int]:
	"""Scheduler worker: re-confirm PesaPal payments still Pending on our side.

	Covers missed IPNs/outages; only looks at recent transactions.
	"""
	settings, error = _get_settings(require_enabled=True, require_credentials=True)
	if error:
		return {"checked": 0, "updated": 0, "skipped_disabled": 1}

	cutoff = add_to_date(now_datetime(), hours=-PENDING_RETENTION_HOURS)
	pending = frappe.get_all(
		"Payment Transaction",
		filters={
			"provider": "PesaPal",
			"status": "Pending",
			"external_id": ["is", "set"],
			"requested_on": [">=", cutoff],
		},
		fields=["name", "external_id"],
		limit=limit,
	)

	updated = 0
	for row in pending:
		try:
			tx_name = frappe.db.get_value("Payment Transaction", row.name, "name")
			if not tx_name:
				continue
			result, confirm_error = _confirm_transaction(settings, tx_name)
			if confirm_error:
				continue
			if result and result.get("processed") and result.get("status") in {"Successful", "Failed", "Cancelled"}:
				updated += 1
		except Exception:
			frappe.log_error(frappe.get_traceback(), "poll_pending_payments failed for a transaction")
			continue

	return {"checked": len(pending), "updated": updated, "skipped_disabled": 0}

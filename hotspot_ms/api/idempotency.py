"""Generic idempotency helper for Hotspot MS public API endpoints.

Hotspot customers pay over flaky mobile-network connections and captive portals
often retry requests (client refresh, router retry, provider retry). Without
idempotency each retry can create a new payment order or a duplicate voucher.

Any whitelisted endpoint can opt in by wrapping its work with:

	idempotency.request_begin(...)
	... do work or return replayed response ...
	idempotency.request_complete(...)
	... or
	idempotency.request_fail(...)

Storage is the `Idempotency Record` doctype. Its `idempotency_key` field is
unique, so racing requests lose the insert race and get the stored response or
an explicit "in progress" signal instead of executing twice.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import frappe
from frappe.utils import now_datetime

DEFAULT_ENDPOINT = "generic"


def canonical_fingerprint(payload: Any) -> str:
	"""Stable SHA-256 fingerprint of a request payload."""
	try:
		text = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=str)
	except Exception:
		text = str(payload)
	return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _document_record(record) -> dict[str, Any]:
	return {
		"name": record.get("name"),
		"status": record.get("status"),
		"payment_ref": record.get("payment_ref"),
	}


def request_begin(
	idempotency_key: str | None,
	endpoint: str = DEFAULT_ENDPOINT,
	fingerprint: str | None = None,
	payment_ref: str | None = None,
) -> tuple[Any, dict[str, Any] | None]:
	"""Start (or replay) an idempotent request.

	Returns a tuple `(record, replay_or_error)`:

	- New request:            (new Document, None) — caller proceeds with the work.
	- Completed replay:       (existing row, {"replayed": True, "response": <stored json>})
	                          Merge the stored response into the reply instead of doing the work again.
	- Failed replay:          (existing row, {"replayed": True, "response": <stored error>})
	                          The caller may decide to surface the stored error or retry.
	- Still in progress:      (None, {"code": "IDEMPOTENCY_IN_PROGRESS"})
	- Missing key:            (None, {"code": "IDEMPOTENCY_KEY_MISSING"})
	- Key reuse with a       (None, {"code": "IDEMPOTENCY_CONFLICT"})
	  different payload      for the same endpoint / different fingerprint.
	"""
	key = (idempotency_key or "").strip()
	if not key:
		return None, {"code": "IDEMPOTENCY_KEY_MISSING", "message": "idempotency_key is required"}

	existing = frappe.get_value(
		"Idempotency Record",
		{"idempotency_key": key},
		["name", "endpoint", "request_fingerprint", "status", "response_payload", "payment_ref"],
		as_dict=True,
	)

	if existing is None:
		try:
			doc = frappe.get_doc(
				{
					"doctype": "Idempotency Record",
					"idempotency_key": key,
					"endpoint": endpoint,
					"status": "In Progress",
					"request_fingerprint": fingerprint or "",
					"payment_ref": payment_ref or "",
				}
			)
			doc.insert(ignore_permissions=True)
			return doc, None
		except frappe.DuplicateEntryError:
			# Lost an insert race: fall through to the storage checks below.
			existing = frappe.get_value(
				"Idempotency Record",
				{"idempotency_key": key},
				["name", "endpoint", "request_fingerprint", "status", "response_payload", "payment_ref"],
				as_dict=True,
			)
			if existing is None:
				return None, {"code": "IDEMPOTENCY_IN_PROGRESS", "message": "Request already in progress, retry shortly"}

	if (existing.get("endpoint") or "") != endpoint:
		return None, {
			"code": "IDEMPOTENCY_CONFLICT",
			"message": "Idempotency key is already used by a different endpoint",
		}

	stored_fingerprint = existing.get("request_fingerprint") or ""
	if fingerprint and stored_fingerprint and stored_fingerprint != fingerprint:
		return None, {
			"code": "IDEMPOTENCY_CONFLICT",
			"message": "Idempotency key is already used with a different payload",
		}

	stored_response: dict[str, Any] | None = None
	if existing.get("response_payload"):
		try:
			parsed = json.loads(existing.response_payload)
			stored_response = parsed if isinstance(parsed, dict) else {"result": parsed}
		except (TypeError, ValueError):
			stored_response = None

	status = existing.get("status") or "In Progress"
	if status == "In Progress":
		return None, {
			"code": "IDEMPOTENCY_IN_PROGRESS",
			"message": "Request already in progress, retry shortly",
		}

	return existing, {"replayed": True, "response": stored_response or {}, "status": status}


def request_complete(record, response: dict[str, Any], payment_ref: str | None = None) -> None:
	"""Store the final successful response so future replays return it verbatim."""
	if record is None or isinstance(record, dict):
		return

	try:
		payload = json.dumps(response, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=str)
	except Exception:
		payload = str(response)

	frappe.db.set_value(
		"Idempotency Record",
		record.name,
		{
			"status": "Completed",
			"response_payload": payload,
			"payment_ref": payment_ref or record.get("payment_ref") or "",
			"completed_on": now_datetime(),
		},
		update_modified=False,
	)
	frappe.db.commit()


def request_fail(record, error: dict[str, Any], payment_ref: str | None = None) -> None:
	"""Store the failure response so identical replays surface the same error."""
	if record is None or isinstance(record, dict):
		return

	try:
		payload = json.dumps(error, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=str)
	except Exception:
		payload = str(error)

	frappe.db.set_value(
		"Idempotency Record",
		record.name,
		{
			"status": "Failed",
			"response_payload": payload,
			"payment_ref": payment_ref or record.get("payment_ref") or "",
			"completed_on": now_datetime(),
		},
		update_modified=False,
	)
	frappe.db.commit()


def mark_payment_ref(record, payment_ref: str) -> None:
	"""Attach a payment reference to an in-progress record for observability."""
	if record is None or isinstance(record, dict) or not payment_ref:
		return
	try:
		frappe.db.set_value(
			"Idempotency Record",
			record.name,
			{"payment_ref": payment_ref},
			update_modified=False,
		)
	except Exception:
		pass

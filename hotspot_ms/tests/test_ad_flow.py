from __future__ import annotations

import secrets
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, now_datetime

from hotspot_ms.api import pesapal
from hotspot_ms.api.portal import (
	DEAUTH_PENDING_PREFIX,
	_ad_delivery_weight,
	_ad_payload,
	_get_today_free_voucher,
	_issue_payment_voucher,
	_normalize_mac,
	_select_rotation_ad,
	activate_voucher,
	claim_free_voucher,
	complete_ad_gate,
	create_session_transfer,
	get_pending_free_gate,
	logout_session,
	redeem_session_transfer,
)
from hotspot_ms.tasks import close_expired_or_used_sessions, process_ad_gates


def _uid(prefix: str) -> str:
	return f"{prefix}-{secrets.token_hex(4)}"


def _mac() -> str:
	return "AA:BB:CC:" + ":".join(secrets.token_hex(1).upper() for _ in range(3))


def _make_plan(name: str, *, is_free: int = 1, **overrides):
	payload = {
		"doctype": "Hotspot Plan",
		"plan_name": name,
		"price": 0 if is_free else 1000,
		"currency": "TZS",
		"is_free": is_free,
		"enabled": 1,
		"requires_ad_view": 1 if is_free else 0,
		"ad_gate_mid": 1 if is_free else 0,
		"ad_gate_end": 1 if is_free else 0,
		"mid_gate_percent": 50,
		"validity_value": 10,
		"validity_unit": "Minutes",
		"max_slices_per_day": 1,
	}
	payload.update(overrides)
	return frappe.get_doc(payload).insert(ignore_permissions=True)


def _make_ad(
	title: str,
	*,
	priority: str = "Normal",
	placements: str = "All",
	status: str = "Active",
	**overrides,
):
	payload = {
		"doctype": "Hotspot Ad",
		"title": title,
		"advertiser_email": "ads@example.test",
		"status": status,
		"priority": priority,
		"ad_type": "Text",
		"ad_placements": placements,
		"views_limit": 1000,
		"views_count": 0,
	}
	payload.update(overrides)
	return frappe.get_doc(payload).insert(ignore_permissions=True)


class TestAdRotation(FrappeTestCase):
	def test_placement_campaign_and_remaining_views_are_respected(self):
		high = _make_ad(_uid("High Pre"), priority="High", placements="Pre-connect")
		low = _make_ad(_uid("Low All"), priority="Low", placements="All")
		ended = _make_ad(
			_uid("Ended"),
			placements="Pre-connect",
			end_date=add_to_date(now_datetime(), days=-2).date(),
		)
		exhausted = _make_ad(
			_uid("Exhausted"), placements="Pre-connect", views_limit=5, views_count=5
		)
		mid_only = _make_ad(_uid("Mid Only"), placements="Mid-session")

		picked: set[str] = set()
		candidates = [high.as_dict(), low.as_dict(), ended.as_dict(), exhausted.as_dict(), mid_only.as_dict()]
		with patch("hotspot_ms.api.portal.frappe.get_all", return_value=candidates):
			for _ in range(150):
				ad = _select_rotation_ad("Pre-connect")
				self.assertIsNotNone(ad)
				picked.add(ad["name"])

		self.assertIn(high.name, picked)
		self.assertIn(low.name, picked)
		self.assertNotIn(ended.name, picked)
		self.assertNotIn(exhausted.name, picked)
		self.assertNotIn(mid_only.name, picked)

	def test_carousel_slides_are_returned_in_order(self):
		urls = ["/files/slide-a.png", "/files/slide-b.png", "/files/slide-c.png"]
		ad = _make_ad(
			_uid("Carousel"),
			ad_type="Image Carousel",
			ad_text="Three great offers",
		)
		for url in urls:
			ad.append("carousel", {"image": url})
		ad.save(ignore_permissions=True)

		payload = _ad_payload(ad.as_dict(), "Pre-connect")
		self.assertEqual(payload["images"], urls)
		self.assertEqual(payload["text"], "Three great offers")

	def test_priority_changes_delivery_weight(self):
		high = _make_ad(_uid("High"), priority="High")
		normal = _make_ad(_uid("Normal"), priority="Normal")
		low = _make_ad(_uid("Low"), priority="Low")

		self.assertGreater(
			_ad_delivery_weight(high.as_dict()), _ad_delivery_weight(normal.as_dict())
		)
		self.assertGreater(
			_ad_delivery_weight(normal.as_dict()), _ad_delivery_weight(low.as_dict())
		)

	def test_mid_session_placement_filters_start_ads(self):
		pre = _make_ad(_uid("Pre"), placements="Pre-connect")
		mid = _make_ad(_uid("Mid"), placements="Mid-session")

		with patch(
			"hotspot_ms.api.portal.frappe.get_all",
			return_value=[pre.as_dict(), mid.as_dict()],
		):
			ad = _select_rotation_ad("Mid-session")

		self.assertIsNotNone(ad)
		self.assertEqual(ad["name"], mid.name)
		self.assertNotEqual(ad["name"], pre.name)


class TestFreeAdGates(FrappeTestCase):
	def setUp(self):
		self.plan = _make_plan(_uid("Free Gate Plan"))
		self.ad = _make_ad(_uid("Start Ad"), placements="All")
		self.mac = _mac()
		self.token = _uid("dev")

	def _claim(self):
		return claim_free_voucher(
			mac_address=self.mac, device_token=self.token, plan=self.plan.name
		)

	def test_start_gate_blocks_internet_until_ad_is_watched(self):
		claim = self._claim()
		self.assertTrue(claim["ok"])
		self.assertEqual(claim["gate_stage"], "start")
		self.assertEqual(claim["requires_ad_view"], 1)

		voucher_code = claim["voucher_code"]
		voucher_name = frappe.db.get_value(
			"Hotspot Voucher", {"voucher_code": voucher_code}, "name"
		)
		self.assertFalse(
			frappe.db.exists("Hotspot Session", {"voucher": voucher_name})
		)

		blocked = activate_voucher(
			voucher_code=voucher_code, mac_address=self.mac, device_token=self.token
		)
		self.assertFalse(blocked["ok"])
		self.assertEqual(blocked["code"], "START_GATE_REQUIRED")

		done = complete_ad_gate(
			stage="start",
			voucher_code=voucher_code,
			mac_address=self.mac,
			device_token=self.token,
			ad_id=self.ad.name,
		)
		self.assertTrue(done["ok"], done)
		session = frappe.get_doc("Hotspot Session", {"session_id": done["session_id"]})
		self.assertEqual(session.gate_state, "Active")
		self.assertEqual(session.start_ad_seen, 1)
		self.assertIsNotNone(session.mid_gate_due)
		self.assertIsNotNone(session.end_gate_due)

		# Only one active session per device.
		second = self._claim()
		self.assertFalse(second["ok"])
		self.assertEqual(second["code"], "ALREADY_CONNECTED")

	def test_mid_gate_pauses_and_resumes(self):
		claim = self._claim()
		started = complete_ad_gate(
			stage="start",
			voucher_code=claim["voucher_code"],
			mac_address=self.mac,
			device_token=self.token,
			ad_id=self.ad.name,
		)
		session_name = frappe.db.get_value(
			"Hotspot Session", {"session_id": started["session_id"]}, "name"
		)
		frappe.db.set_value(
			"Hotspot Session",
			session_name,
			"mid_gate_due",
			add_to_date(now_datetime(), minutes=-1),
		)

		process_ad_gates()
		session = frappe.get_doc("Hotspot Session", session_name)
		self.assertEqual(session.gate_state, "Mid Pending")
		self.assertTrue((session.terminate_cause or "").startswith(DEAUTH_PENDING_PREFIX))

		pending = get_pending_free_gate(
			mac_address=self.mac, device_token=self.token
		)
		self.assertTrue(pending["pending"])
		self.assertEqual(pending["gate_stage"], "mid")

		done = complete_ad_gate(
			stage="mid",
			voucher_code=claim["voucher_code"],
			session_id=started["session_id"],
			mac_address=self.mac,
			device_token=self.token,
			ad_id=self.ad.name,
		)
		self.assertTrue(done["ok"], done)
		session.reload()
		self.assertEqual(session.mid_ad_seen, 1)
		self.assertEqual(session.gate_state, "Active")
		self.assertFalse((session.terminate_cause or "").startswith(DEAUTH_PENDING_PREFIX))

	def test_free_session_is_limited_to_one_per_day(self):
		claim = self._claim()
		started = complete_ad_gate(
			stage="start",
			voucher_code=claim["voucher_code"],
			mac_address=self.mac,
			device_token=self.token,
			ad_id=self.ad.name,
		)
		voucher_name = frappe.db.get_value(
			"Hotspot Voucher", {"voucher_code": claim["voucher_code"]}, "name"
		)
		past = add_to_date(now_datetime(), minutes=-5)
		frappe.db.set_value(
			"Hotspot Voucher",
			voucher_name,
			{"current_slice_expires_on": past, "expires_on": past},
		)

		close_expired_or_used_sessions()
		session_name = frappe.db.get_value(
			"Hotspot Session", {"session_id": started["session_id"]}, "name"
		)
		session = frappe.get_doc("Hotspot Session", session_name)
		self.assertEqual(session.session_status, "Expired")
		self.assertEqual(session.gate_state, "Complete")

		pending = get_pending_free_gate(voucher_code=claim["voucher_code"])
		self.assertFalse(pending["pending"])

		# The daily free allowance is already used, so a second session is
		# refused instead of handing out another slice.
		blocked_claim = self._claim()
		self.assertFalse(blocked_claim["ok"])
		self.assertEqual(blocked_claim["code"], "FREE_LIMIT_REACHED")

	def test_end_gate_runs_before_a_second_configured_slice(self):
		self.plan = _make_plan(_uid("Two Slice Plan"), max_slices_per_day=2)
		claim = self._claim()
		started = complete_ad_gate(
			stage="start",
			voucher_code=claim["voucher_code"],
			mac_address=self.mac,
			device_token=self.token,
			ad_id=self.ad.name,
		)
		voucher_name = frappe.db.get_value(
			"Hotspot Voucher", {"voucher_code": claim["voucher_code"]}, "name"
		)
		past = add_to_date(now_datetime(), minutes=-5)
		frappe.db.set_value(
			"Hotspot Voucher",
			voucher_name,
			{"current_slice_expires_on": past, "expires_on": past},
		)

		close_expired_or_used_sessions()
		session_name = frappe.db.get_value(
			"Hotspot Session", {"session_id": started["session_id"]}, "name"
		)
		session = frappe.get_doc("Hotspot Session", session_name)
		self.assertEqual(session.session_status, "Expired")
		self.assertEqual(session.gate_state, "End Pending")

		pending = get_pending_free_gate(voucher_code=claim["voucher_code"])
		self.assertTrue(pending["pending"])
		self.assertEqual(pending["gate_stage"], "end")

		blocked_claim = self._claim()
		self.assertFalse(blocked_claim["ok"])
		self.assertEqual(blocked_claim["code"], "END_GATE_REQUIRED")

		done = complete_ad_gate(
			stage="end",
			voucher_code=claim["voucher_code"],
			session_id=started["session_id"],
			mac_address=self.mac,
			device_token=self.token,
			ad_id=self.ad.name,
			watched_seconds=6,
		)
		self.assertTrue(done["ok"], done)
		session.reload()
		self.assertEqual(session.end_ad_seen, 1)
		self.assertEqual(session.gate_state, "Complete")

		next_claim = self._claim()
		self.assertTrue(next_claim["ok"], next_claim)
		self.assertEqual(next_claim["gate_stage"], "start")

	def test_logout_completes_a_single_daily_session(self):
		claim = self._claim()
		started = complete_ad_gate(
			stage="start",
			voucher_code=claim["voucher_code"],
			mac_address=self.mac,
			device_token=self.token,
			ad_id=self.ad.name,
		)
		logout_session(started["session_id"])
		session = frappe.get_doc(
			"Hotspot Session", {"session_id": started["session_id"]}
		)
		self.assertEqual(session.session_status, "Closed")
		self.assertEqual(session.gate_state, "Complete")


class TestSessionTransfer(FrappeTestCase):
	def setUp(self):
		self.paid_plan = _make_plan(_uid("Paid Plan"), is_free=0)
		self.free_plan = _make_plan(_uid("Free Plan"))
		self.mac = _mac()
		self.token = _uid("dev")

	def _paid_session(self):
		voucher = _issue_payment_voucher(self.paid_plan.name)
		started = activate_voucher(
			voucher_code=voucher.voucher_code, mac_address=self.mac, device_token=self.token
		)
		self.assertTrue(started["ok"], started)
		return voucher, started

	def test_paid_session_transfers_once(self):
		voucher, started = self._paid_session()
		transfer = create_session_transfer(session_id=started["session_id"])
		self.assertTrue(transfer["ok"], transfer)
		self.assertTrue(transfer["transfer_url"].startswith("http"))
		self.assertTrue(transfer["qr_data_uri"].startswith("data:image/svg+xml;base64,"))

		again = create_session_transfer(session_id=started["session_id"])
		self.assertFalse(again["ok"])
		self.assertEqual(again["code"], "TRANSFER_LIMIT")

		raw_token = parse_qs(urlsplit(transfer["transfer_url"]).query)["transfer_token"][0]
		new_mac = _mac()
		new_token = _uid("dev2")
		redeemed = redeem_session_transfer(
			token=raw_token, mac_address=new_mac, device_token=new_token
		)
		self.assertTrue(redeemed["ok"], redeemed)
		self.assertEqual(redeemed["voucher_code"], voucher.voucher_code)

		source = frappe.get_doc(
			"Hotspot Session", {"session_id": started["session_id"]}
		)
		self.assertEqual(source.session_status, "Transferred")

		new_session = frappe.get_doc(
			"Hotspot Session", {"session_id": redeemed["session_id"]}
		)
		self.assertEqual(new_session.session_status, "Open")
		self.assertEqual(new_session.mac_address, _normalize_mac(new_mac))
		self.assertEqual(new_session.device_token, new_token)

		replay = redeem_session_transfer(
			token=raw_token, mac_address=new_mac, device_token=new_token
		)
		self.assertFalse(replay["ok"])
		self.assertEqual(replay["code"], "TRANSFER_NOT_PENDING")

	def test_free_session_cannot_be_transferred(self):
		claim = claim_free_voucher(
			mac_address=self.mac, device_token=self.token, plan=self.free_plan.name
		)
		started = complete_ad_gate(
			stage="start",
			voucher_code=claim["voucher_code"],
			mac_address=self.mac,
			device_token=self.token,
			ad_id=None,
		)
		self.assertTrue(started["ok"], started)

		result = create_session_transfer(session_id=started["session_id"])
		self.assertFalse(result["ok"])
		self.assertEqual(result["code"], "TRANSFER_PAID_ONLY")


class TestDeviceIdentityLookup(FrappeTestCase):
	def test_today_voucher_matches_mac_or_browser_token(self):
		plan = _make_plan(_uid("Identity Plan"))
		mac = _mac()
		token = _uid("dev")
		claim = claim_free_voucher(
			mac_address=mac, device_token=token, plan=plan.name
		)
		self.assertTrue(claim["ok"], claim)

		by_mac = _get_today_free_voucher(mac, fields=["name", "voucher_code"])
		self.assertIsNotNone(by_mac)
		self.assertEqual(by_mac["voucher_code"], claim["voucher_code"])

		by_token = _get_today_free_voucher(
			_mac(), device_token=token, fields=["name", "voucher_code"]
		)
		self.assertIsNotNone(by_token)
		self.assertEqual(by_token["voucher_code"], claim["voucher_code"])


class TestPesapalPolling(FrappeTestCase):
	def test_unknown_payment_returns_not_found(self):
		with patch.object(pesapal, "_get_settings", return_value=({"doc": None}, None)):
			result = pesapal.check_pesapal_payment(_uid("missing"))
		self.assertFalse(result["ok"])
		self.assertEqual(result["code"], "PAYMENT_NOT_FOUND")

	def test_successful_payment_reports_checkout_and_voucher(self):
		payment_ref = _uid("pay")
		tx = frappe.get_doc(
			{
				"doctype": "Payment Transaction",
				"payment_ref": payment_ref,
				"status": "Successful",
				"plan": _make_plan(_uid("Poll Plan"), is_free=0).name,
				"amount": 1000,
				"currency": "TZS",
				"provider": "PesaPal",
			}
		).insert(ignore_permissions=True)

		with patch.object(pesapal, "_get_settings", return_value=({"doc": None}, None)):
			result = pesapal.check_pesapal_payment(payment_ref)

		self.assertTrue(result["ok"])
		self.assertEqual(result["status"], "Successful")
		self.assertTrue(result["confirmed"])
		self.assertEqual(result["checkout_url"], "")

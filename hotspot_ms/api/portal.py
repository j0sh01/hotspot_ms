from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import random
import secrets
import string
import subprocess
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from typing import Any

import frappe
from frappe.utils import add_to_date, cint, flt, get_datetime, get_url, now_datetime

from hotspot_ms.defaults import ensure_default_hotspot_plans

DEAUTH_PENDING_PREFIX = "DEAUTH_PENDING|"


def _error(message: str, code: str = "ERROR") -> dict[str, Any]:
    return {"ok": False, "code": code, "message": frappe._(message)}


def _success(message: str, **data: Any) -> dict[str, Any]:
    res = {"ok": True, "message": frappe._(message)}
    res.update(data)
    return res


def _get_plan(plan_name: str):
    return frappe.get_doc("Hotspot Plan", plan_name)


def _resolve_voucher(voucher_code: str):
    voucher_name = frappe.db.get_value(
        "Hotspot Voucher", {"voucher_code": voucher_code}, "name"
    )
    if not voucher_name:
        return None
    return frappe.get_doc("Hotspot Voucher", voucher_name)


def generate_unique_voucher_code(length: int = 7) -> str:
    # secrets (not random): these codes are money - a predictable code lets
    # anyone guess a not-yet-sold voucher and use it for free.
    # Alphabet specifically excludes 0, O, 1, I, l to avoid user confusion
    alphabet = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
    while True:
        code = "".join(secrets.choice(alphabet) for _ in range(length))
        if not frappe.db.exists("Hotspot Voucher", {"voucher_code": code}):
            return code


_VALIDITY_MINUTES = {"minute": 1, "hour": 60, "day": 1440}


def _validity_minutes(row: dict[str, Any]) -> int:
    unit = (row.get("validity_unit") or "Days").strip().lower().rstrip("s")
    value = cint(row.get("validity_value")) or 1
    return max(1, value * _VALIDITY_MINUTES.get(unit, 1440))


def _get_today_free_voucher(
    mac_address: str,
    device_token: str | None = None,
    fields: list[str] | None = None,
):
    """Today's complimentary voucher for a device, across all enabled free plans.

    The device is matched by MAC or, when the portal supplies a browser
    identity token, by that token as well (phones rotate MACs freely).
    """
    device_token = _normalize_token(device_token)
    if not mac_address and not device_token:
        return None

    free_plan_names = [
        row.name
        for row in frappe.get_all(
            "Hotspot Plan", filters={"enabled": 1, "is_free": 1}, fields=["name"], ignore_permissions=True
        )
    ]
    if not free_plan_names:
        return None

    today_start = now_datetime().replace(hour=0, minute=0, second=0, microsecond=0)
    wanted = list(fields or ["name"])
    filters: dict[str, Any] = {
        "plan": ["in", free_plan_names],
        "generated_on": (">=", today_start),
    }
    or_filters: list[list[str]] | None = None
    if mac_address and device_token:
        or_filters = [
            ["device_mac", "=", mac_address],
            ["device_token", "=", device_token],
        ]
    elif device_token:
        filters["device_token"] = device_token
    else:
        filters["device_mac"] = mac_address

    rows = frappe.get_all(
        "Hotspot Voucher",
        filters=filters,
        or_filters=or_filters,
        fields=wanted,
        order_by="generated_on desc",
        limit=1,
        ignore_permissions=True,
    )
    return rows[0] if rows else None


def _get_free_plan_usage(
    mac_address: str,
    extra_plan_fields: list[str] | None = None,
    device_token: str | None = None,
):
    """(plan_row, voucher_row) describing the free tier this MAC is on today.

    Prefers the plan of an existing today-voucher (per-plan behavior: slices,
    validity and ad rules all follow what the device actually claimed), falling
    back to the deterministic default free plan.
    """
    wanted = ["name"]
    for extra in extra_plan_fields or []:
        if extra not in wanted:
            wanted.append(extra)

    voucher = _get_today_free_voucher(
        mac_address,
        device_token=device_token,
        fields=["name", "plan", "ad_slices_used", "status", "device_token"],
    )
    if voucher and voucher.plan:
        plan = frappe.get_value("Hotspot Plan", voucher.plan, wanted, as_dict=True)
        if plan and cint(plan.enabled if "enabled" in wanted else 1):
            return plan, voucher

    return _get_active_free_plan(wanted), None


def _get_active_free_plan(fields: list[str] | None = None):
    """Return the single free plan the portal should offer, deterministically.

    Every free-tier endpoint needs "the" free plan, and each used to run its own
    ``limit=1`` query with no ordering, so enabling two free plans made the
    granted plan depend on row order. Prefer the shortest trial, then cheapest.
    """
    wanted = list(fields or ["name"])
    for extra in ("name", "price", "validity_value", "validity_unit"):
        if extra not in wanted:
            wanted.append(extra)

    rows = frappe.get_all(
        "Hotspot Plan",
        filters={"enabled": 1, "is_free": 1},
        fields=wanted,
        ignore_permissions=True,
    )
    if not rows:
        return None

    return min(
        rows,
        key=lambda row: (
            _validity_minutes(row),
            flt(row.get("price")),
            row["name"],
        ),
    )


def _issue_payment_voucher(plan_name: str, customer: str | None = None):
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


def _compute_expiry(activated_on, plan_doc):
    validity_value = cint(plan_doc.validity_value) or 1
    validity_unit = (plan_doc.validity_unit or "Days").lower()
    if validity_unit.startswith("minute"):
        return add_to_date(activated_on, minutes=validity_value)
    if validity_unit.startswith("hour"):
        return add_to_date(activated_on, hours=validity_value)
    return add_to_date(activated_on, days=validity_value)


def _prepare_free_slice(voucher, plan_doc):
    """Start a fresh free slice on an existing daily voucher."""
    now = now_datetime()
    expiry = _compute_expiry(now, plan_doc)
    voucher.ad_slices_used = cint(voucher.ad_slices_used) + 1
    voucher.current_slice_expires_on = expiry
    voucher.expires_on = expiry
    if not voucher.activated_on:
        voucher.activated_on = now
    voucher.status = "Active"
    voucher.save(ignore_permissions=True)
    return expiry


def _remaining_session_minutes(expires_on) -> int:
    if not expires_on:
        return 0

    remaining_seconds = (get_datetime(expires_on) - now_datetime()).total_seconds()
    if remaining_seconds <= 0:
        return 0

    return max(1, int(math.ceil(remaining_seconds / 60)))


def _normalize_mac(mac_address: str | None) -> str:
    value = (mac_address or "").strip().lower()
    if not value:
        return ""

    compact = "".join(ch for ch in value if ch.isalnum())
    if len(compact) == 12 and all(ch in "0123456789abcdef" for ch in compact):
        return ":".join(compact[i : i + 2] for i in range(0, 12, 2))

    return value


def _normalize_ip(ip_address: str | None) -> str:
    return (ip_address or "").strip()


def _normalize_token(device_token: str | None) -> str:
    """Browser-held identity token; the secondary device identifier that
    survives MAC randomization on modern phones."""
    return (device_token or "").strip()[:128]


def _normalize_host_port(value: str | None) -> str:
    text = (value or "").strip()
    if not text:
        return ""

    parsed = urlsplit(text if "://" in text else f"//{text}", scheme="http")
    host_port = parsed.netloc or parsed.path
    return host_port.strip().strip("/")


def _b64decode_text(value: str) -> str:
    text = (value or "").strip().replace(" ", "+")
    if not text:
        return ""

    padding = (-len(text)) % 4
    if padding:
        text += "=" * padding

    return base64.b64decode(text).decode("utf-8", errors="replace").strip()


def _normalize_opennds_payload(payload: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for key, value in (payload or {}).items():
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        normalized[key.strip()] = text

    aliases = {
        "client_hid": "hid",
        "clientipaddress": "clientip",
        "clientmacaddress": "clientmac",
        "gateway_addr": "gatewayaddress",
        "gateway_port": "gatewayport",
        "token": "tok",
    }
    for source, target in aliases.items():
        if source in normalized and target not in normalized:
            normalized[target] = normalized[source]

    return normalized


def _decode_opennds_secure_fas(fas_value: str | None) -> dict[str, Any]:
    text = (fas_value or "").strip()
    if not text:
        return {}

    decoded = _b64decode_text(text)
    if not decoded:
        return {}

    if "&" not in decoded and ", " in decoded:
        decoded = decoded.replace(", ", "&")

    parsed = dict(parse_qsl(decoded, keep_blank_values=True))
    return _normalize_opennds_payload(parsed)


def get_opennds_captive_context(form_dict: Any | None = None) -> dict[str, Any]:
    """
    Normalize captive portal parameters from openNDS.
    Supports insecure redirects and secure level 1 base64 payloads.
    """
    args = dict(form_dict or {})
    context = _normalize_opennds_payload(args)
    secure_payload = _decode_opennds_secure_fas(context.get("fas"))
    if secure_payload:
        context.update(secure_payload)
        context["secure_fas"] = True
    else:
        context["secure_fas"] = False

    if not context.get("clientip") and context.get("authaction"):
        try:
            auth_url = urlsplit(context["authaction"])
            for key, value in parse_qsl(auth_url.query, keep_blank_values=True):
                key = key.strip()
                value = value.strip()
                if (
                    key
                    in {
                        "clientip",
                        "clientmac",
                        "gatewayname",
                        "hid",
                        "gatewayaddress",
                        "authdir",
                        "originurl",
                        "clientif",
                        "tok",
                        "gatewayport",
                    }
                    and value
                ):
                    context.setdefault(key, value)
        except Exception:
            pass

    return context


def _get_opennds_fas_key(nas_device: str | None = None) -> str:
    nas_name = _resolve_nas_device(nas_device)
    if not nas_name:
        nas = frappe.get_all(
            "Nas Device",
            filters={"enabled": 1},
            ignore_permissions=True,
            fields=["name"],
            limit=1,
        )
        nas_name = nas[0]["name"] if nas else ""

    if not nas_name:
        return ""

    nas_doc = frappe.get_doc("Nas Device", nas_name)
    key = (nas_doc.get("opennds_fas_key") or "").strip()
    if key:
        return key
    return (frappe.conf.get("opennds_fas_key") or "").strip()


def _get_opennds_gateway_port(nas_device: str | None = None) -> str:
    nas_name = _resolve_nas_device(nas_device)
    if not nas_name:
        nas = frappe.get_all(
            "Nas Device",
            filters={"enabled": 1},
            ignore_permissions=True,
            fields=["name"],
            limit=1,
        )
        nas_name = nas[0]["name"] if nas else ""

    if not nas_name:
        return "2050"

    nas_doc = frappe.get_doc("Nas Device", nas_name)
    return str(cint(nas_doc.get("opennds_gateway_port") or 2050) or 2050)


def _compute_opennds_return_token(hid: str, faskey: str) -> str:
    return hashlib.sha256(
        f"{(hid or '').strip()}{(faskey or '').strip()}".encode()
    ).hexdigest()


def _push_wireguard_authentication(
    nas_device: str | None,
    mac_address: str | None,
    session_minutes: int | float,
    voucher_code: str = "",
) -> bool:
    """
    Directly push instant SSH ndsctl auth command to the target router over WireGuard VPN (0.01 seconds).
    """
    nas_name = _resolve_nas_device(nas_device)
    mac = _normalize_mac(mac_address)
    if not nas_name or not mac or not session_minutes:
        return False

    try:
        nas_doc = frappe.get_doc("Nas Device", nas_name)
        vpn_ip = (nas_doc.get("vpn_ip_address") or "").strip()
        if not vpn_ip:
            return False

        minutes = max(1, int(session_minutes))
        cmd = [
            "ssh",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "ConnectTimeout=3",
            f"root@{vpn_ip}",
            f"ndsctl auth {mac} {minutes}",
        ]
        res = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=4
        )
        return res.returncode == 0
    except Exception:
        pass

    return False


@frappe.whitelist()
def generate_opennds_fas_key(name: str | None = None) -> dict[str, Any]:
    """Generate a shared secret for openNDS secure FAS and save it to the NAS record."""
    alphabet = string.ascii_letters + string.digits
    key = "".join(secrets.choice(alphabet) for _ in range(16))

    if name:
        doc = frappe.get_doc("Nas Device", name)
        doc.opennds_fas_key = key
        doc.save(ignore_permissions=True)
        frappe.db.commit()

    return _success("FAS key generated", opennds_fas_key=key)


def _is_data_exhausted(voucher) -> bool:
    limit = flt(voucher.data_limit_mb)
    if limit <= 0:
        return False
    return flt(voucher.data_used_mb) >= limit


def _sync_voucher_status(voucher) -> bool:
    """Keep voucher status in sync with expiry and data limits."""
    now = now_datetime()
    changed = False

    if (
        voucher.expires_on
        and get_datetime(voucher.expires_on) <= now
        and voucher.status != "Expired"
    ):
        voucher.status = "Expired"
        changed = True
    elif _is_data_exhausted(voucher) and voucher.status not in {
        "Used",
        "Expired",
        "Blocked",
    }:
        voucher.status = "Used"
        changed = True

    if changed:
        voucher.save(ignore_permissions=True)

    return changed


def _consume_voucher_on_termination(voucher) -> bool:
    """
    Consume a voucher immediately when an admin terminates the session.
    This closes the reuse loophole that remains if the voucher stays Active.
    """
    if not voucher or voucher.status in {"Expired", "Blocked", "Used"}:
        return False

    voucher.status = "Used"
    voucher.save(ignore_permissions=True)
    return True


def _validate_device_reuse(
    voucher, mac_address: str | None = None, ip_address: str | None = None
) -> dict[str, Any] | None:
    """
    Strict one-device policy:
    - Prefer MAC lock when available.
    - Fall back to IP lock if MAC is unavailable in the captive payload.
    """
    bound_mac = _normalize_mac(voucher.device_mac)
    incoming_mac = _normalize_mac(mac_address)
    bound_ip = _normalize_ip(voucher.ip_address)
    incoming_ip = _normalize_ip(ip_address)

    if bound_mac:
        if incoming_mac and incoming_mac != bound_mac:
            return _error("Voucher is locked to another device", "DEVICE_MISMATCH")
        if not incoming_mac:
            return _error(
                "Client MAC is required for this voucher", "MISSING_CLIENT_MAC"
            )
        return None

    if (
        bound_ip
        and incoming_ip
        and incoming_ip != bound_ip
        and voucher.status in {"Active", "Used", "Expired"}
    ):
        return _error("Voucher is already bound to another client", "DEVICE_MISMATCH")

    return None


AD_PLACEMENT_PRE = "Pre-connect"
AD_PLACEMENT_MID = "Mid-session"
AD_PLACEMENT_END = "End-of-session"

GATE_STAGE_START = "start"
GATE_STAGE_MID = "mid"
GATE_STAGE_END = "end"

GATE_STATE_ACTIVE = "Active"
GATE_STATE_MID = "Mid Pending"
GATE_STATE_END = "End Pending"
GATE_STATE_COMPLETE = "Complete"

_PRIORITY_WEIGHTS = {"high": 4.0, "normal": 2.0, "low": 1.0}


def _device_open_sessions(
    mac_address: str | None,
    device_token: str | None = None,
    fields: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Open sessions belonging to a device, matched by MAC or browser token."""
    mac = _normalize_mac(mac_address)
    token = _normalize_token(device_token)
    or_filters = []
    if mac:
        or_filters.append(["mac_address", "=", mac])
    if token:
        or_filters.append(["device_token", "=", token])
    if not or_filters:
        return []

    return frappe.get_all(
        "Hotspot Session",
        filters={"session_status": "Open"},
        or_filters=or_filters,
        fields=fields
        or [
            "name",
            "session_id",
            "voucher",
            "session_status",
            "mac_address",
            "ip_address",
            "device_token",
            "gate_state",
            "mid_ad_seen",
            "mid_gate_due",
            "end_ad_seen",
            "end_gate_due",
        ],
        order_by="start_time desc",
        ignore_permissions=True,
    )


def _latest_session_for_voucher(
    voucher_name: str,
    statuses: list[str] | None = None,
    fields: list[str] | None = None,
) -> dict[str, Any] | None:
    if not voucher_name:
        return None
    filters: dict[str, Any] = {"voucher": voucher_name}
    if statuses:
        filters["session_status"] = ["in", statuses]
    rows = frappe.get_all(
        "Hotspot Session",
        filters=filters,
        fields=fields
        or [
            "name",
            "session_id",
            "voucher",
            "session_status",
            "mac_address",
            "device_token",
            "gate_state",
            "start_ad_seen",
            "mid_ad_seen",
            "end_ad_seen",
            "mid_gate_due",
            "end_gate_due",
            "start_time",
            "stop_time",
        ],
        order_by="start_time desc",
        limit=1,
        ignore_permissions=True,
    )
    return rows[0] if rows else None


def _session_pending_gate(session: dict[str, Any] | None) -> str | None:
    """Return ``mid``/``end`` when the session is currently behind an ad gate."""
    if not session:
        return None

    if (session.get("gate_state") or "") == GATE_STATE_MID:
        return GATE_STAGE_MID

    if (session.get("gate_state") or "") == GATE_STATE_END:
        return GATE_STAGE_END

    mid_due = session.get("mid_gate_due")
    if (
        session.get("session_status") == "Open"
        and mid_due
        and not cint(session.get("mid_ad_seen"))
        and get_datetime(mid_due) <= now_datetime()
    ):
        return GATE_STAGE_MID

    return None


def _mid_gate_due(start_time, expires_on, percent: int):
    start = get_datetime(start_time)
    end = get_datetime(expires_on)
    total_seconds = max((end - start).total_seconds(), 60)
    pct = min(max(cint(percent) or 50, 1), 99)
    return add_to_date(start, seconds=int(total_seconds * pct / 100))


def _queue_gate_deauth(session, reason: str) -> None:
    """Ask the router to disconnect a client for a gate without closing its session.

    ``request_session_deauth`` is for final disconnects: it terminates the
    session and consumes the voucher. A gate is temporary, so only the
    router-facing marker is written here and the session stays Open.
    """
    if not (session.mac_address or session.ip_address):
        return
    marker = f"{DEAUTH_PENDING_PREFIX}{reason}"
    current = (session.terminate_cause or "").strip()
    if current.startswith(DEAUTH_PENDING_PREFIX):
        return
    session.terminate_cause = marker


def _clear_gate_deauth(session) -> None:
    current = (session.terminate_cause or "").strip()
    if current.startswith(DEAUTH_PENDING_PREFIX):
        base = current[len(DEAUTH_PENDING_PREFIX) :].strip() or "Ad gate cleared"
        session.terminate_cause = f"{base} (cleared)"


def _ad_priority_weight(ad: dict[str, Any]) -> float:
    return _PRIORITY_WEIGHTS.get((ad.get("priority") or "Normal").strip().lower(), 2.0)


def _ad_matches_placement(ad: dict[str, Any], placement: str) -> bool:
    value = (ad.get("ad_placements") or "All").strip().lower()
    if not value or value == "all":
        return True
    return value == (placement or "").strip().lower()


def _ad_is_live(ad: dict[str, Any], now=None) -> bool:
    today = (now or now_datetime()).date()
    start_date = ad.get("start_date")
    end_date = ad.get("end_date")
    if start_date and get_datetime(start_date).date() > today:
        return False
    if end_date and get_datetime(end_date).date() < today:
        return False
    return True


def _ad_delivery_weight(ad: dict[str, Any]) -> float:
    """Priority weight, reduced as the campaign exhausts, boosted when behind pace."""
    limit = cint(ad.get("views_limit"))
    views = cint(ad.get("views_count"))
    base = _ad_priority_weight(ad)

    if limit > 0:
        remaining = max(limit - views, 0)
        base *= max(remaining / limit, 0.05)

        end_date = ad.get("end_date")
        if end_date:
            now = now_datetime()
            end_dt = get_datetime(end_date)
            start_dt = get_datetime(ad.get("start_date")) if ad.get("start_date") else now
            total = max((end_dt - start_dt).total_seconds(), 1)
            elapsed = min(max((now - start_dt).total_seconds(), 0), total)
            expected = limit * (elapsed / total)
            if views < expected:
                base *= 1 + min((expected - views) / max(limit, 1), 1.5)

    return max(base, 0.001)


def _pick_weighted_ad(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    if len(candidates) == 1:
        return candidates[0]
    weights = [_ad_delivery_weight(ad) for ad in candidates]
    return random.choices(candidates, weights=weights, k=1)[0]


def _select_rotation_ad(
    placement: str,
    mac_address: str | None = None,
    device_token: str | None = None,
    session: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Choose an eligible ad for a placement using priority + fair rotation."""
    now = now_datetime()
    rows = frappe.get_all(
        "Hotspot Ad",
        filters={"status": "Active"},
        fields=[
            "name",
            "title",
            "ad_type",
            "ad_text",
            "video_file",
            "image_file",
            "cta_url",
            "cta_label",
            "priority",
            "ad_placements",
            "start_date",
            "end_date",
            "views_limit",
            "views_count",
            "min_watch_seconds",
        ],
        ignore_permissions=True,
    )

    candidates = [
        ad
        for ad in rows
        if _ad_is_live(ad, now)
        and (
            cint(ad.get("views_limit")) <= 0
            or cint(ad.get("views_count")) < cint(ad.get("views_limit"))
        )
        and _ad_matches_placement(ad, placement)
    ]
    if not candidates:
        return None

    last_ad = (session or {}).get("last_ad")
    if last_ad and len(candidates) > 1:
        without_last = [ad for ad in candidates if ad.get("name") != last_ad]
        if without_last:
            candidates = without_last

    return _pick_weighted_ad(candidates)


def _ad_image_urls(ad: dict[str, Any]) -> list[str]:
    """Every image the guest should see: the ordered slides, else the banner."""
    name = ad.get("name")
    if name and name != "Fallback":
        rows = frappe.get_all(
            "Hotspot Ad Image",
            filters={
                "parent": name,
                "parenttype": "Hotspot Ad",
                "parentfield": "carousel",
            },
            fields=["image"],
            order_by="idx asc",
            ignore_permissions=True,
        )
        images = [row["image"] for row in rows if row.get("image")]
        if images:
            return images

    banner = ad.get("image_file")
    return [banner] if banner else []


def _ad_payload(ad: dict[str, Any], placement: str) -> dict[str, Any]:
    return {
        "name": ad.get("name"),
        "title": ad.get("title") or frappe._("Sponsor"),
        "ad_type": ad.get("ad_type") or "Text",
        "text": ad.get("ad_text") or "",
        "cta_url": ad.get("cta_url") or "",
        "cta_label": ad.get("cta_label") or frappe._("Learn more"),
        "video_file": ad.get("video_file") or "",
        "image": ad.get("image_file") or "",
        "images": _ad_image_urls(ad),
        "min_watch_seconds": cint(ad.get("min_watch_seconds")),
        "placement": placement,
    }


def _fallback_ad(placement: str) -> dict[str, Any]:
    return {
        "name": "Fallback",
        "title": frappe._("Welcome to KiliGrid WiFi"),
        "ad_type": "Text",
        "text": frappe._("Your free access is supported by local advertisers."),
        "cta_url": "",
        "cta_label": frappe._("Learn more"),
        "video_file": "",
        "image": "",
        "images": [],
        "min_watch_seconds": 0,
        "placement": placement,
    }


def _log_ad_impression(
    ad_id: str | None,
    mac_address: str | None = None,
    ip_address: str | None = None,
    session: str | None = None,
    placement: str | None = None,
    gate_stage: str | None = None,
) -> None:
    if not ad_id or ad_id == "Fallback":
        return
    try:
        ad = frappe.get_doc("Hotspot Ad", ad_id)
        ad.views_count = cint(ad.views_count) + 1
        if cint(ad.views_limit) > 0 and ad.views_count >= cint(ad.views_limit):
            ad.status = "Completed"
        ad.save(ignore_permissions=True)

        log = frappe.new_doc("Hotspot Ad View Log")
        log.ad = ad_id
        log.session = session
        log.placement = placement
        log.gate_stage = gate_stage
        log.viewer_mac = mac_address
        log.viewer_ip = ip_address
        log.insert(ignore_permissions=True)
    except Exception as e:
        frappe.log_error(f"Error logging ad view: {e}", "Ad Platform Error")


def _to_mb(octets: float) -> float:
    return round((flt(octets) / 1024 / 1024), 2)


def _resolve_nas_device(nas_identifier: str | None) -> str | None:
    if not nas_identifier:
        return None

    value = _normalize_host_port(nas_identifier) or (nas_identifier or "").strip()
    if not value:
        return None

    if frappe.db.exists("Nas Device", value):
        return value

    for field in ("device_name", "short_name", "ip_address"):
        name = frappe.db.get_value("Nas Device", {field: value}, "name")
        if name:
            return name

    return None


def _find_restorable_voucher(mac_address: str, nas_name: str | None = None):
    if not mac_address:
        return None

    rows = frappe.get_all(
        "Hotspot Voucher",
        filters={"device_mac": mac_address, "status": "Active"},
        fields=["name", "last_nas", "expires_on", "modified"],
        order_by="expires_on desc, modified desc",
        ignore_permissions=True,
    )

    for row in rows:
        # Relaxed NAS check to support roaming / mismatched NAS IDs
        # if row.get("last_nas") and nas_name and row.get("last_nas") != nas_name:
        #     continue

        voucher = frappe.get_doc("Hotspot Voucher", row["name"])
        if _sync_voucher_status(voucher):
            frappe.db.commit()

        if voucher.status != "Active":
            continue

        if voucher.expires_on and get_datetime(voucher.expires_on) <= now_datetime():
            continue

        return voucher

    return None


def _validate_nas_access(nas_identifier: str | None, secret: str | None):
    nas_name = _resolve_nas_device(nas_identifier)
    if not nas_name:
        return None, _error("Unknown NAS device", "INVALID_NAS")

    nas_doc = frappe.get_doc("Nas Device", nas_name)
    expected_secret = (nas_doc.get_password("shared_secret") or "").strip()
    provided_secret = (secret or "").strip()

    if not expected_secret or not provided_secret:
        return None, _error("Missing NAS shared secret", "MISSING_NAS_SECRET")

    if not hmac.compare_digest(expected_secret, provided_secret):
        return None, _error("Invalid NAS shared secret", "INVALID_NAS_SECRET")

    if not cint(nas_doc.enabled):
        return None, _error("NAS device is disabled", "NAS_DISABLED")

    return nas_doc, None


def _build_status_url(
    session_id: str, voucher_code: str, upstream_redir: str | None = None
) -> str:
    params = {"session_id": session_id, "voucher_code": voucher_code}
    if upstream_redir:
        params["upstream_redir"] = upstream_redir
    return frappe.utils.get_url(f"/hotspot/status?{urlencode(params)}")


def _append_query(base_url: str, query: dict[str, str]) -> str:
    parsed = urlsplit(base_url)
    existing_query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    existing_query.update(
        {k: v for k, v in query.items() if v is not None and str(v).strip() != ""}
    )
    return urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urlencode(existing_query),
            parsed.fragment,
        )
    )


def _default_opennds_authdir() -> str:
    """
    openNDS uses a virtual auth directory. If the captive payload omits it,
    fall back to the documented default.
    """
    return "opennds_auth"


def _check_voucher_only_mode() -> None:
    """Reject payment creation while the portal runs in voucher-only mode.

    The gateway logic (Snippe/PesaPal create endpoints) is untouched - only the
    two create_*_payment entry points refuse to start when the site has switched
    to voucher-only mode. The message is clear and in the user's language.
    """
    try:
        settings = frappe.get_single("Hotspot Settings")
    except Exception:
        return
    if cint(settings.voucher_only_mode):
        frappe.throw(
            _("This portal is in voucher-only mode. Buy a voucher from the support number on the login page.")
        )


@frappe.whitelist()
def generate_voucher_from_sms_payment(
    amount: int | str,
    phone_number: str,
    reference: str,
    plan_name: str | None = None,
) -> dict[str, Any]:
    """
    Called by the Auto Vocha Flutter app when a Mixx by Yas payment SMS is received.
    Generates a voucher for the matching plan and returns the voucher code.
    """
    amount = int(flt(amount))

    # --- Find plan by name or by price ---
    if plan_name:
        plan_exists = frappe.db.exists(
            "Hotspot Plan", {"name": plan_name, "enabled": 1}
        )
        if not plan_exists:
            # Try matching by plan_name field
            plan_name_match = frappe.db.get_value(
                "Hotspot Plan", {"plan_name": plan_name, "enabled": 1}, "name"
            )
            if not plan_name_match:
                return _error(f"No active plan found with name: {plan_name}")
            plan_name = plan_name_match
    else:
        # Fallback: match by price
        plan_name = frappe.db.get_value(
            "Hotspot Plan", {"price": amount, "enabled": 1, "is_free": 0}, "name"
        )
        if not plan_name:
            return _error(f"No active plan found for amount: {amount}")

    # --- Deduplicate: check if this reference was already processed ---
    existing = (
        frappe.db.get_value(
            "Hotspot Voucher",
            {"custom_sms_reference": reference},
            ["name", "voucher_code"],
            as_dict=True,
        )
        if frappe.db.has_column("Hotspot Voucher", "custom_sms_reference")
        else None
    )

    if existing:
        return _success(
            "Voucher already exists for this payment",
            voucher_code=existing.voucher_code,
            plan_name=plan_name,
        )

    # --- Generate new voucher ---
    voucher = _issue_payment_voucher(plan_name)

    # Optionally store the SMS reference for deduplication
    try:
        if frappe.db.has_column("Hotspot Voucher", "custom_sms_reference"):
            frappe.db.set_value(
                "Hotspot Voucher", voucher.name, "custom_sms_reference", reference
            )
    except Exception:
        pass

    # --- Create Payment Transaction for accounting and history ---
    try:
        tx = frappe.new_doc("Payment Transaction")
        tx.payment_ref = reference
        tx.status = "Successful"
        tx.plan = plan_name
        tx.amount = amount
        tx.voucher = voucher.name
        tx.requested_on = now_datetime()
        tx.completed_on = now_datetime()
        tx.provider_response_message = "Auto-generated from SMS via Auto Vocha"
        tx.insert(ignore_permissions=True)
    except Exception as e:
        frappe.log_error(
            f"Failed to create Payment Transaction for {reference}: {e}",
            "SMS Payment Error",
        )

    frappe.db.commit()

    return _success(
        "Voucher generated successfully",
        voucher_code=voucher.voucher_code,
        plan_name=plan_name,
        amount=amount,
        phone_number=phone_number,
    )


@frappe.whitelist(allow_guest=True)
def report_provision_result(
    nas_identifier: str | None = None,
    secret: str | None = None,
    result: str | None = None,
    agent_version: str | None = None,
) -> dict[str, Any]:
    """Called by the provisioning script once its self-checks finish.

    Authenticated with the NAS shared secret, like the other router endpoints.
    Stores the outcome on the Nas Device so the form can show what happened and
    when the box was last provisioned.
    """
    nas_doc, error = _validate_nas_access(nas_identifier, secret)
    if error:
        return error

    try:
        parsed = json.loads(result) if result else {}
    except Exception:
        parsed = {"raw": (result or "")[:4000]}

    nas_doc.provision_result = frappe.as_json(parsed)[:4000]
    nas_doc.last_provisioned_on = now_datetime()
    if agent_version:
        nas_doc.agent_version = (agent_version or "")[:140]
    nas_doc.save(ignore_permissions=True)
    frappe.db.commit()

    return _success("Provision result recorded", nas_device=nas_doc.name)


@frappe.whitelist(allow_guest=True)
def get_packages() -> dict[str, Any]:

    plans = frappe.get_all(
        "Hotspot Plan",
        filters={"enabled": 1},
        ignore_permissions=True,
        fields=[
            "name",
            "plan_name",
            "price",
            "currency",
            "validity_value",
            "validity_unit",
            "data_limit_mb",
            "download_kbps",
            "upload_kbps",
            "description",
            "is_free",
            "requires_ad_view",
        ],
        order_by="price asc",
    )

    for p in plans:
        p.plan_name = frappe._(p.plan_name)
        p.description = frappe._(p.description)
        if p.validity_unit:
            p.validity_unit = frappe._(p.validity_unit)

    return _success("Packages fetched", packages=plans)


def _has_claimed_free_today(mac_address: str, plan_name: str) -> bool:
    """Check if this MAC already claimed a free voucher today."""
    if not mac_address:
        return False

    today_start = now_datetime().replace(hour=0, minute=0, second=0, microsecond=0)
    existing = frappe.get_all(
        "Hotspot Voucher",
        filters={
            "plan": plan_name,
            "device_mac": mac_address,
            "generated_on": (">=", today_start),
        },
        fields=["name"],
        ignore_permissions=True,
        limit=1,
    )
    return bool(existing)


@frappe.whitelist(allow_guest=True)
def claim_free_voucher(
    mac_address: str | None = None,
    ip_address: str | None = None,
    nas_device: str | None = None,
    tok: str | None = None,
    redir: str | None = None,
    authaction: str | None = None,
    fas: str | None = None,
    gatewayaddress: str | None = None,
    gatewayport: str | None = None,
    authdir: str | None = None,
    hid: str | None = None,
    plan: str | None = None,
    device_token: str | None = None,
) -> dict[str, Any]:
    """Claim a free voucher.

    For ad-gated plans the voucher is issued but **not** activated: the start ad
    must be completed through ``complete_ad_gate`` first. Internet therefore
    stays locked even if the guest refreshes or calls the API directly.
    """
    mac_address = _normalize_mac(mac_address)
    device_token = _normalize_token(device_token)
    ip_address = _normalize_ip(ip_address)

    if not mac_address and not device_token:
        return _error("Device MAC address is required for free access", "MISSING_MAC")

    # One active session per device. A second voucher must not stack on top of
    # the first one, and the guest is shown the session they already own.
    existing_open = _device_open_sessions(mac_address, device_token)
    if existing_open:
        row = existing_open[0]
        return {
            "ok": False,
            "code": "ALREADY_CONNECTED",
            "message": frappe._("This device already has an active session."),
            "session_id": row.get("session_id"),
            "voucher_code": frappe.db.get_value(
                "Hotspot Voucher", row.get("voucher"), "voucher_code"
            ),
            "gate_state": row.get("gate_state"),
        }

    # Resolve the free plan: the one the guest tapped in the portal, or the
    # deterministic default when no plan was specified.
    free_plan = None
    if (plan or "").strip():
        plan_row = frappe.get_value(
            "Hotspot Plan", (plan or "").strip(), ["name", "enabled", "is_free"], as_dict=True
        )
        if not plan_row or not cint(plan_row.enabled) or not cint(plan_row.is_free):
            return _error("Selected free plan is currently unavailable", "INVALID_FREE_PLAN")
        free_plan = plan_row
    else:
        free_plan = _get_active_free_plan(["name"])
        if not free_plan:
            return _error("No free plan is currently available", "NO_FREE_PLAN")

    plan_name = free_plan["name"]

    today = _get_today_free_voucher(
        mac_address,
        device_token=device_token,
        fields=[
            "name",
            "plan",
            "ad_slices_used",
            "status",
            "voucher_code",
            "device_mac",
            "device_token",
        ],
    )

    voucher = None
    plan_doc = None
    if today:
        voucher = frappe.get_doc("Hotspot Voucher", today["name"])
        plan_doc = _get_plan(voucher.plan)
        if not cint(plan_doc.is_free):
            voucher = None
            plan_doc = None
        else:
            plan_name = voucher.plan
            max_slices = cint(plan_doc.max_slices_per_day) or 1
            if cint(voucher.ad_slices_used) >= max_slices:
                return _error(
                    "You have already used your free access today. Come back tomorrow!"
                    if max_slices <= 1
                    else "You have reached your daily limit of free access.",
                    "FREE_LIMIT_REACHED",
                )

            latest = _latest_session_for_voucher(voucher.name)
            if (
                cint(plan_doc.ad_gate_end)
                and latest
                and (latest.get("gate_state") or "") == GATE_STATE_END
                and not cint(latest.get("end_ad_seen"))
            ):
                return {
                    "ok": False,
                    "code": "END_GATE_REQUIRED",
                    "message": frappe._(
                        "Watch the final sponsor ad before starting another free session."
                    ),
                    "voucher_code": voucher.voucher_code,
                    "session_id": latest.get("session_id"),
                    "plan": plan_name,
                    "gate_stage": GATE_STAGE_END,
                }

    if not voucher:
        plan_doc = frappe.get_doc("Hotspot Plan", plan_name)
        voucher = frappe.new_doc("Hotspot Voucher")
        voucher.voucher_code = f"FREE-{secrets.token_hex(5).upper()}"
        voucher.status = "New"
        voucher.is_complimentary = 1
        voucher.plan = plan_doc.name
        voucher.device_mac = mac_address
        voucher.device_token = device_token
        if ip_address:
            voucher.ip_address = ip_address
        if flt(plan_doc.data_limit_mb) > 0:
            voucher.data_limit_mb = flt(plan_doc.data_limit_mb)
        voucher.ad_slices_used = 0
        voucher.insert(ignore_permissions=True)
        frappe.db.commit()
    else:
        # Keep the identity binding current when the browser token was absent
        # on the first claim (older portal versions did not send it).
        changed = False
        if mac_address and voucher.device_mac != mac_address:
            voucher.device_mac = mac_address
            changed = True
        if device_token and voucher.device_token != device_token:
            voucher.device_token = device_token
            changed = True
        if ip_address and voucher.ip_address != ip_address:
            voucher.ip_address = ip_address
            changed = True
        if changed:
            voucher.save(ignore_permissions=True)
            frappe.db.commit()

    requires_ad_view = cint(plan_doc.requires_ad_view)

    if requires_ad_view:
        # Hard start gate: issue the voucher, but do not authorize the device.
        return {
            "ok": True,
            "message": frappe._("Watch a short sponsor ad to unlock free access."),
            "voucher_code": voucher.voucher_code,
            "requires_ad_view": 1,
            "gate_stage": GATE_STAGE_START,
            "plan": plan_doc.name,
            "mid_gate": cint(plan_doc.ad_gate_mid),
            "end_gate": cint(plan_doc.ad_gate_end),
        }

    _prepare_free_slice(voucher, plan_doc)
    frappe.db.commit()

    result = activate_voucher(
        voucher_code=voucher.voucher_code,
        mac_address=mac_address or voucher.device_mac,
        ip_address=ip_address,
        nas_device=nas_device,
        device_token=device_token,
        start_ad_seen=True,
    )
    if not result.get("ok"):
        return result

    result["voucher_code"] = voucher.voucher_code
    result["requires_ad_view"] = requires_ad_view
    result["mid_gate"] = cint(plan_doc.ad_gate_mid)
    result["end_gate"] = cint(plan_doc.ad_gate_end)

    redirect_result = build_opennds_redirect(
        session_id=result.get("session_id"),
        voucher_code=voucher.voucher_code,
        tok=tok,
        redir=redir,
        authaction=authaction,
        fas=fas,
        gatewayaddress=gatewayaddress,
        gatewayport=gatewayport,
        authdir=authdir,
        hid=hid,
        nas_device=nas_device,
    )
    if redirect_result.get("ok"):
        result["redirect_url"] = redirect_result.get("redirect_url")

    validity_str = f"{plan_doc.validity_value} {plan_doc.validity_unit or 'Minutes'}"
    result["message"] = frappe._(
        "Free access granted! Enjoy your {0} free session."
    ).format(validity_str)
    return result


@frappe.whitelist(allow_guest=True)
def payment_transaction_status(payment_ref: str) -> dict[str, Any]:
    payment_ref = (payment_ref or "").strip()
    if not payment_ref:
        return _error("payment_ref is required", "MISSING_PAYMENT_REF")

    tx = frappe.get_value(
        "Payment Transaction",
        {"payment_ref": payment_ref},
        [
            "name",
            "payment_ref",
            "status",
            "plan",
            "voucher",
            "provider_response_message",
            "requested_on",
            "completed_on",
        ],
        as_dict=True,
    )
    if not tx:
        return _error("Payment transaction not found", "PAYMENT_NOT_FOUND")

    return _success("Payment status fetched", payment=tx)


@frappe.whitelist(allow_guest=True)
def check_pending_paid_voucher(
    mac_address: str | None = None, device_token: str | None = None
) -> dict[str, Any]:
    """
    Checks if this MAC address has a paid-but-unused voucher from a successful
    Payment Transaction. This handles the case where the user paid, closed
    the browser, and the webhook auto-activate failed or was skipped.
    Returns the payment_ref so the frontend can call activate_paid_access.
    """
    mac_address = _normalize_mac(mac_address)
    device_token = _normalize_token(device_token)
    if not mac_address and not device_token:
        return {"ok": False, "found": False}

    # Find successful payments whose metadata contains this MAC
    # and whose voucher is still "New" (not yet activated)
    transactions = frappe.get_all(
        "Payment Transaction",
        filters={"status": "Successful"},
        fields=[
            "name",
            "payment_ref",
            "voucher",
            "webhook_payload",
            "metadata_json",
            "plan",
        ],
        order_by="completed_on desc",
        limit=20,
        ignore_permissions=True,
    )

    for tx in transactions:
        voucher_name = (tx.get("voucher") or "").strip()
        if not voucher_name:
            continue

        # Only match vouchers that are still "New" (unused)
        voucher_status = frappe.db.get_value("Hotspot Voucher", voucher_name, "status")
        if voucher_status != "New":
            continue

        # PesaPal stores the portal metadata on the transaction itself; the
        # webhook payload is the Snippe-era location. Check both.
        import json as _json

        meta = {}
        for raw in (tx.get("metadata_json"), tx.get("webhook_payload")):
            try:
                payload = _json.loads(raw or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            candidate = payload.get("metadata")
            if not isinstance(candidate, dict):
                candidate = (payload.get("data") or {}).get("metadata")
            if isinstance(candidate, dict) and candidate:
                meta = candidate
                break

        stored_mac = _normalize_mac(meta.get("mac_address") or "")
        stored_token = _normalize_token(meta.get("device_token") or "")
        if (mac_address and stored_mac == mac_address) or (
            device_token and stored_token == device_token
        ):
            return {
                "ok": True,
                "found": True,
                "payment_ref": tx.get("payment_ref"),
                "voucher": voucher_name,
                "plan": tx.get("plan") or "",
            }

    return {"ok": True, "found": False}


@frappe.whitelist(allow_guest=True)
def activate_paid_access(
    payment_ref: str,
    mac_address: str | None = None,
    ip_address: str | None = None,
    nas_device: str | None = None,
    tok: str | None = None,
    redir: str | None = None,
    authaction: str | None = None,
    fas: str | None = None,
    gatewayaddress: str | None = None,
    gatewayport: str | None = None,
    authdir: str | None = None,
    hid: str | None = None,
    device_token: str | None = None,
) -> dict[str, Any]:
    payment_ref = (payment_ref or "").strip()
    if not payment_ref:
        return _error("payment_ref is required", "MISSING_PAYMENT_REF")

    tx = frappe.get_value(
        "Payment Transaction",
        {"payment_ref": payment_ref},
        ["name", "status", "plan", "voucher", "customer"],
        as_dict=True,
    )
    if not tx:
        return _error("Payment transaction not found", "PAYMENT_NOT_FOUND")

    status = (tx.get("status") or "").strip()
    if status != "Successful":
        if status in {"Failed", "Cancelled"}:
            return _error(f"Payment is {status.lower()}", "PAYMENT_NOT_SUCCESSFUL")
        return _error("Payment is still pending", "PAYMENT_PENDING")

    voucher_name = (tx.get("voucher") or "").strip()
    voucher = (
        frappe.get_doc("Hotspot Voucher", voucher_name)
        if voucher_name and frappe.db.exists("Hotspot Voucher", voucher_name)
        else None
    )
    if not voucher:
        plan_name = (tx.get("plan") or "").strip()
        if not plan_name:
            return _error("Paid transaction has no plan", "MISSING_PLAN")
        voucher = _issue_payment_voucher(plan_name, customer=tx.get("customer"))
        frappe.db.set_value(
            "Payment Transaction",
            tx["name"],
            "voucher",
            voucher.name,
            update_modified=True,
        )

    activated = activate_voucher(
        voucher_code=voucher.voucher_code,
        mac_address=mac_address,
        ip_address=ip_address,
        nas_device=nas_device,
        customer=tx.get("customer"),
        device_token=device_token,
    )
    if not activated.get("ok"):
        return activated

    redirect_result = build_opennds_redirect(
        session_id=activated.get("session_id"),
        voucher_code=voucher.voucher_code,
        tok=tok,
        redir=redir,
        authaction=authaction,
        fas=fas,
        gatewayaddress=gatewayaddress,
        gatewayport=gatewayport,
        authdir=authdir,
        hid=hid,
        nas_device=nas_device,
    )
    if not redirect_result.get("ok"):
        return redirect_result

    return _success(
        "Payment confirmed and access granted",
        payment_ref=payment_ref,
        voucher_code=voucher.voucher_code,
        session_id=activated.get("session_id"),
        redirect_url=redirect_result.get("redirect_url"),
    )


@frappe.whitelist(allow_guest=True)
def verify_voucher(
    voucher_code: str,
    mac_address: str | None = None,
    ip_address: str | None = None,
) -> dict[str, Any]:
    voucher_code = (voucher_code or "").strip()
    if not voucher_code:
        return _error("Voucher code is required", "MISSING_VOUCHER")

    voucher = _resolve_voucher(voucher_code)
    if not voucher:
        return _error("Voucher not found", "INVALID_VOUCHER")

    plan_doc = _get_plan(voucher.plan)
    if _sync_voucher_status(voucher):
        frappe.db.commit()

    device_error = _validate_device_reuse(
        voucher, mac_address=mac_address, ip_address=ip_address
    )
    if device_error:
        return device_error

    if voucher.status in {"Blocked", "Expired", "Used"}:
        return _error(f"Voucher is {voucher.status.lower()}", "VOUCHER_NOT_USABLE")

    if not plan_doc.enabled:
        return _error("Voucher plan is currently unavailable", "PLAN_DISABLED")

    remaining_mb = None
    if flt(voucher.data_limit_mb) > 0:
        remaining_mb = max(
            round(flt(voucher.data_limit_mb) - flt(voucher.data_used_mb), 2), 0
        )

    return _success(
        "Voucher is valid",
        voucher={
            "code": voucher.voucher_code,
            "status": voucher.status,
            "plan": voucher.plan,
            "expires_on": voucher.expires_on,
            "data_limit_mb": voucher.data_limit_mb,
            "data_used_mb": voucher.data_used_mb,
            "remaining_mb": remaining_mb,
        },
        plan={
            "name": plan_doc.plan_name,
            "validity_value": plan_doc.validity_value,
            "validity_unit": plan_doc.validity_unit,
            "download_kbps": plan_doc.download_kbps,
            "upload_kbps": plan_doc.upload_kbps,
        },
    )


@frappe.whitelist(allow_guest=True)
def activate_voucher(
    voucher_code: str,
    mac_address: str | None = None,
    ip_address: str | None = None,
    nas_device: str | None = None,
    customer: str | None = None,
    device_token: str | None = None,
    start_ad_seen: bool = False,
) -> dict[str, Any]:
    voucher_code = (voucher_code or "").strip()
    if not voucher_code:
        return _error("Voucher code is required", "MISSING_VOUCHER")

    voucher = _resolve_voucher(voucher_code)
    if not voucher:
        return _error("Voucher not found", "INVALID_VOUCHER")

    plan_doc = _get_plan(voucher.plan)
    if _sync_voucher_status(voucher):
        frappe.db.commit()

    mac_address = _normalize_mac(mac_address)
    ip_address = _normalize_ip(ip_address)
    device_token = _normalize_token(device_token)

    device_error = _validate_device_reuse(
        voucher, mac_address=mac_address, ip_address=ip_address
    )
    if device_error:
        return device_error

    if voucher.status in {"Blocked", "Expired", "Used"}:
        return _error(f"Voucher is {voucher.status.lower()}", "VOUCHER_NOT_USABLE")

    # A free plan with a start ad may only be authorized by the ad gate.
    if (
        cint(plan_doc.is_free)
        and cint(plan_doc.requires_ad_view)
        and not start_ad_seen
    ):
        return {
            "ok": False,
            "code": "START_GATE_REQUIRED",
            "message": frappe._("Watch the start sponsor ad to unlock this free session."),
            "voucher_code": voucher.voucher_code,
            "gate_stage": GATE_STAGE_START,
        }

    # One active session per device, even when the new voucher is different.
    other_device_sessions = [
        row
        for row in _device_open_sessions(mac_address, device_token)
        if row.get("voucher") != voucher.name
    ]
    if other_device_sessions:
        row = other_device_sessions[0]
        return {
            "ok": False,
            "code": "ALREADY_CONNECTED",
            "message": frappe._("This device already has an active session."),
            "session_id": row.get("session_id"),
            "voucher_code": frappe.db.get_value(
                "Hotspot Voucher", row.get("voucher"), "voucher_code"
            ),
        }

    existing_open_session = frappe.get_all(
        "Hotspot Session",
        filters={"voucher": voucher.name, "session_status": "Open"},
        ignore_permissions=True,
        fields=["name", "session_id", "mac_address", "ip_address"],
        order_by="start_time desc",
        limit=1,
    )
    if existing_open_session:
        open_session = existing_open_session[0]
        open_mac = _normalize_mac(open_session.get("mac_address"))
        open_ip = _normalize_ip(open_session.get("ip_address"))
        if open_mac and mac_address and open_mac != mac_address:
            return _error(
                "Voucher is already active on another device", "DEVICE_MISMATCH"
            )
        if open_ip and ip_address and open_ip != ip_address:
            return _error(
                "Voucher is already active on another device", "DEVICE_MISMATCH"
            )
        return _success("Voucher already active", session_id=open_session["session_id"])

    now = now_datetime()
    if voucher.status == "New":
        voucher.status = "Active"

    if not voucher.activated_on:
        voucher.activated_on = now

    if not voucher.expires_on:
        voucher.expires_on = _compute_expiry(voucher.activated_on, plan_doc)

    if flt(voucher.data_limit_mb) <= 0 and flt(plan_doc.data_limit_mb) > 0:
        voucher.data_limit_mb = plan_doc.data_limit_mb

    if mac_address:
        voucher.device_mac = mac_address
    if device_token:
        voucher.device_token = device_token
    if ip_address:
        voucher.ip_address = ip_address
    resolved_nas = _resolve_nas_device(nas_device)
    if resolved_nas:
        voucher.last_nas = resolved_nas
    if customer:
        voucher.customer = customer

    voucher.save(ignore_permissions=True)

    session = frappe.new_doc("Hotspot Session")
    session.session_id = f"HS-{secrets.token_hex(6).upper()}"
    session.session_status = "Open"
    session.voucher = voucher.name
    session.customer = voucher.customer
    session.nas_device = resolved_nas
    session.mac_address = voucher.device_mac
    session.device_token = voucher.device_token
    session.ip_address = voucher.ip_address
    session.start_time = now
    session.start_ad_seen = 1 if start_ad_seen or not cint(plan_doc.requires_ad_view) else 0
    session.mid_ad_seen = 0
    session.end_ad_seen = 0
    session.gate_state = GATE_STATE_ACTIVE

    if cint(plan_doc.is_free):
        if cint(plan_doc.ad_gate_mid):
            session.mid_gate_due = _mid_gate_due(
                now, voucher.expires_on, cint(plan_doc.mid_gate_percent) or 50
            )
        if cint(plan_doc.ad_gate_end):
            session.end_gate_due = voucher.expires_on

    session.insert(ignore_permissions=True)

    frappe.db.commit()

    # Trigger 0.01s WireGuard VPN direct push to the specific router if reachable
    session_mins = _remaining_session_minutes(voucher.expires_on) or cint(plan_doc.validity_value)
    _push_wireguard_authentication(
        nas_device=resolved_nas,
        mac_address=voucher.device_mac,
        session_minutes=session_mins,
        voucher_code=voucher.voucher_code,
    )

    return _success(
        "Voucher activated",
        session_id=session.session_id,
        voucher={
            "code": voucher.voucher_code,
            "status": voucher.status,
            "plan": voucher.plan,
            "expires_on": voucher.expires_on,
            "data_limit_mb": voucher.data_limit_mb,
            "data_used_mb": voucher.data_used_mb,
        },
    )


@frappe.whitelist(allow_guest=True)
def build_opennds_redirect(
    session_id: str,
    voucher_code: str,
    tok: str | None = None,
    redir: str | None = None,
    authaction: str | None = None,
    fas: str | None = None,
    gatewayaddress: str | None = None,
    gatewayport: str | None = None,
    authdir: str | None = None,
    hid: str | None = None,
    nas_device: str | None = None,
) -> dict[str, Any]:
    """
    Build a browser redirect URL for openNDS FAS flow.
    - If authaction/fas + tok are present: return gateway auth URL with tok + redir.
    - Else: fallback directly to hotspot status page.
    """
    session_id = (session_id or "").strip()
    voucher_code = (voucher_code or "").strip()
    tok = (tok or "").strip()
    authaction = (authaction or "").strip()
    fas = (fas or "").strip()
    gatewayaddress = (gatewayaddress or "").strip()
    gatewayport = (gatewayport or "").strip()
    authdir = (authdir or "").strip()
    hid = (hid or "").strip()
    nas_device = (nas_device or "").strip()

    if not session_id:
        return _error("session_id is required", "MISSING_SESSION")
    if not voucher_code:
        return _error("voucher_code is required", "MISSING_VOUCHER")

    status_url = _build_status_url(session_id, voucher_code, upstream_redir=redir)

    if gatewayaddress and hid:
        faskey = _get_opennds_fas_key(nas_device)
        if not faskey:
            return _error("Missing openNDS FAS key", "MISSING_FAS_KEY")

        return_token = _compute_opennds_return_token(hid, faskey)
        host_port = _normalize_host_port(gatewayaddress)
        port = gatewayport or _get_opennds_gateway_port(nas_device) or "2050"
        if not host_port or host_port.split(":")[0].replace(".", "").isdigit():
            host_port = f"status.client:{port}"
        elif ":" not in host_port:
            host_port = f"{host_port}:{port}"

        auth_path = (authdir or _default_opennds_authdir()).lstrip("/")
        auth_base = f"http://{host_port}/{auth_path}/"
        redirect_url = _append_query(
            auth_base, {"tok": return_token, "redir": status_url}
        )
        return _success(
            "Redirect URL prepared",
            redirect_url=redirect_url,
            status_url=status_url,
            mode="fas-secure",
        )

    if not authaction and gatewayaddress:
        host_port = _normalize_host_port(gatewayaddress)
        port = gatewayport or _get_opennds_gateway_port(nas_device) or "2050"
        if not host_port or host_port.split(":")[0].replace(".", "").isdigit():
            host_port = f"status.client:{port}"
        elif ":" not in host_port:
            host_port = f"{host_port}:{port}"
        auth_path = (authdir or _default_opennds_authdir()).lstrip("/")
        authaction = f"http://{host_port}/{auth_path}/"

    auth_base = authaction or (fas if fas and fas.startswith("http") else None)
    if auth_base and tok:
        redirect_url = _append_query(auth_base, {"tok": tok, "redir": status_url})
        return _success(
            "Redirect URL prepared",
            redirect_url=redirect_url,
            status_url=status_url,
            mode="fas",
        )

    return _success(
        "Status URL prepared",
        redirect_url=status_url,
        status_url=status_url,
        mode="direct",
    )


@frappe.whitelist(allow_guest=True)
def session_status(
    voucher_code: str | None = None, session_id: str | None = None
) -> dict[str, Any]:
    filters = {"session_status": "Open"}
    if session_id:
        filters["session_id"] = session_id
    elif voucher_code:
        voucher_name = frappe.db.get_value(
            "Hotspot Voucher", {"voucher_code": voucher_code}, "name"
        )
        if not voucher_name:
            return _error("Voucher not found", "INVALID_VOUCHER")
        filters["voucher"] = voucher_name
    else:
        return _error("voucher_code or session_id is required", "MISSING_FILTER")

    session = frappe.get_all(
        "Hotspot Session",
        filters=filters,
        ignore_permissions=True,
        fields=[
            "name",
            "session_id",
            "session_status",
            "voucher",
            "customer",
            "mac_address",
            "ip_address",
            "start_time",
            "stop_time",
            "input_octets",
            "output_octets",
            "total_mb",
            "device_token",
            "gate_state",
            "mid_ad_seen",
            "end_ad_seen",
            "mid_gate_due",
            "end_gate_due",
        ],
        order_by="start_time desc",
        limit=1,
    )
    if not session:
        return _error("No active session", "NO_ACTIVE_SESSION")

    s = session[0]
    if not flt(s.get("total_mb")):
        total_mb = _to_mb(flt(s.get("input_octets")) + flt(s.get("output_octets")))
        s["total_mb"] = total_mb
        frappe.db.set_value(
            "Hotspot Session", s["name"], "total_mb", total_mb, update_modified=False
        )

    voucher = frappe.get_doc("Hotspot Voucher", s["voucher"])
    plan_doc = _get_plan(voucher.plan)
    remaining_mb = None
    if flt(voucher.data_limit_mb) > 0:
        remaining_mb = max(
            round(flt(voucher.data_limit_mb) - flt(voucher.data_used_mb), 2), 0
        )

    transfer_used = frappe.db.exists(
        "Hotspot Session Transfer",
        {"source_session": s["name"], "status": ["in", ["Pending", "Used"]]},
    )
    can_transfer = bool(not cint(plan_doc.is_free) and not transfer_used)
    pending_gate = _session_pending_gate(s)

    return _success(
        "Session status fetched",
        session={
            "session_id": s.get("session_id"),
            "status": s.get("session_status"),
            "mac_address": s.get("mac_address"),
            "ip_address": s.get("ip_address"),
            "start_time": s.get("start_time"),
            "total_mb": s.get("total_mb"),
            "gate_state": s.get("gate_state"),
            "pending_gate": pending_gate,
            "can_transfer": can_transfer,
            "is_free": cint(plan_doc.is_free),
        },
        voucher={
            "code": voucher.voucher_code,
            "status": voucher.status,
            "expires_on": voucher.expires_on,
            "data_limit_mb": voucher.data_limit_mb,
            "data_used_mb": voucher.data_used_mb,
            "remaining_mb": remaining_mb,
        },
    )


@frappe.whitelist(allow_guest=True)
def restore_active_access(
    nas_identifier: str,
    secret: str,
    mac_address: str,
    ip_address: str | None = None,
) -> dict[str, Any]:
    """
    Allow the router to restore a valid authenticated client after reboot/power loss.
    The router supplies the reconnecting client MAC/IP and a NAS shared secret.
    Frappe decides whether there is still a valid active voucher and returns the
    remaining session time so openNDS can reauthenticate without resetting the plan.
    """
    nas_doc, error = _validate_nas_access(nas_identifier, secret)
    if error:
        return error

    mac_address = _normalize_mac(mac_address)
    ip_address = _normalize_ip(ip_address)
    if not mac_address:
        return _error("mac_address is required", "MISSING_MAC")

    voucher = _find_restorable_voucher(mac_address, nas_name=nas_doc.name)
    if not voucher:
        return _success("No restorable access", allow=False, mac_address=mac_address)

    device_error = _validate_device_reuse(
        voucher, mac_address=mac_address, ip_address=ip_address
    )
    if device_error:
        return _success(
            "Active voucher belongs to another device",
            allow=False,
            code=device_error.get("code") or "DEVICE_MISMATCH",
            mac_address=mac_address,
        )

    if voucher.expires_on and get_datetime(voucher.expires_on) <= now_datetime():
        _sync_voucher_status(voucher)
        frappe.db.commit()
        return _success("Voucher already expired", allow=False, mac_address=mac_address)

    other_sessions = [
        row
        for row in _device_open_sessions(mac_address)
        if row.get("voucher") != voucher.name
    ]
    if other_sessions:
        return _success(
            "Another voucher is already active on this device",
            allow=False,
            code="ALREADY_CONNECTED",
            mac_address=mac_address,
            session_id=other_sessions[0].get("session_id"),
        )

    open_session_rows = frappe.get_all(
        "Hotspot Session",
        filters={"voucher": voucher.name, "session_status": "Open"},
        fields=[
            "name",
            "session_id",
            "session_status",
            "mac_address",
            "ip_address",
            "nas_device",
            "gate_state",
            "mid_ad_seen",
            "mid_gate_due",
            "end_ad_seen",
            "end_gate_due",
        ],
        order_by="start_time desc",
        limit=1,
        ignore_permissions=True,
    )

    if open_session_rows:
        pending_gate = _session_pending_gate(open_session_rows[0])
        if pending_gate:
            gated_session = frappe.get_doc("Hotspot Session", open_session_rows[0]["name"])
            gated_session.gate_state = (
                GATE_STATE_MID if pending_gate == GATE_STAGE_MID else GATE_STATE_END
            )
            _queue_gate_deauth(
                gated_session,
                "Mid-session ad gate"
                if pending_gate == GATE_STAGE_MID
                else "End-of-session ad gate",
            )
            gated_session.save(ignore_permissions=True)
            frappe.db.commit()
            return _success(
                "Ad gate is pending",
                allow=False,
                code="AD_GATE_PENDING",
                gate_stage=pending_gate,
                mac_address=mac_address,
                session_id=gated_session.session_id,
                voucher_code=voucher.voucher_code,
            )

    if open_session_rows:
        session = frappe.get_doc("Hotspot Session", open_session_rows[0]["name"])
        session_changed = False
        if ip_address and session.ip_address != ip_address:
            session.ip_address = ip_address
            session_changed = True
        if session.nas_device != nas_doc.name:
            session.nas_device = nas_doc.name
            session_changed = True
        if session_changed:
            session.save(ignore_permissions=True)
    else:
        session = frappe.new_doc("Hotspot Session")
        session.session_id = f"HS-{secrets.token_hex(6).upper()}"
        session.session_status = "Open"
        session.voucher = voucher.name
        session.customer = voucher.customer
        session.nas_device = nas_doc.name
        session.mac_address = mac_address
        session.ip_address = ip_address
        session.start_time = now_datetime()
        session.insert(ignore_permissions=True)

    voucher_changed = False
    if ip_address and voucher.ip_address != ip_address:
        voucher.ip_address = ip_address
        voucher_changed = True
    if voucher.last_nas != nas_doc.name:
        voucher.last_nas = nas_doc.name
        voucher_changed = True
    if voucher_changed:
        voucher.save(ignore_permissions=True)

    frappe.db.commit()

    session_timeout_minutes = _remaining_session_minutes(voucher.expires_on)
    if session_timeout_minutes <= 0:
        return _success("Voucher already expired", allow=False, mac_address=mac_address)

    return _success(
        "Active access restored",
        allow=True,
        mac_address=mac_address,
        ip_address=ip_address,
        voucher_code=voucher.voucher_code,
        session_id=session.session_id,
        session_timeout_minutes=session_timeout_minutes,
        expires_on=voucher.expires_on,
    )


@frappe.whitelist(allow_guest=True)
def logout_session(session_id: str) -> dict[str, Any]:
    session_name = frappe.db.get_value(
        "Hotspot Session", {"session_id": session_id}, "name"
    )
    if not session_name:
        return _error("Session not found", "INVALID_SESSION")

    session = frappe.get_doc("Hotspot Session", session_name)
    if session.session_status != "Open":
        return _success("Session already closed", session_id=session.session_id)

    now = now_datetime()
    session.session_status = "Closed"
    session.stop_time = now
    if not flt(session.total_mb):
        session.total_mb = _to_mb(
            flt(session.input_octets) + flt(session.output_octets)
        )

    # A free plan with an exit ad still owes that ad, even on a manual logout.
    end_gate_required = False
    if session.voucher:
        try:
            voucher_doc = frappe.get_doc("Hotspot Voucher", session.voucher)
            plan_doc = _get_plan(voucher_doc.plan)
            end_gate_required = bool(
                cint(plan_doc.is_free)
                and cint(plan_doc.ad_gate_end)
                and cint(plan_doc.max_slices_per_day or 1) > 1
                and not cint(session.end_ad_seen)
            )
        except Exception:
            frappe.log_error(frappe.get_traceback(), "Could not resolve plan for end gate")
    session.gate_state = GATE_STATE_END if end_gate_required else GATE_STATE_COMPLETE
    if end_gate_required:
        session.end_gate_due = session.end_gate_due or now
    session.save(ignore_permissions=True)

    if session.voucher:
        voucher = frappe.get_doc("Hotspot Voucher", session.voucher)
        _sync_voucher_status(voucher)

    frappe.db.commit()
    return _success("Session closed", session_id=session.session_id)


@frappe.whitelist()
def request_session_deauth(
    session_id: str, reason: str | None = None
) -> dict[str, Any]:
    """
    Queue a session for router-side deauthentication from Desk.
    The OpenWrt agent polls the pending marker and applies ndsctl deauth.
    """
    session_id = (session_id or "").strip()
    if not session_id:
        return _error("session_id is required", "MISSING_SESSION")

    session_name = frappe.db.get_value(
        "Hotspot Session", {"session_id": session_id}, "name"
    )
    if not session_name:
        return _error("Session not found", "INVALID_SESSION")

    session = frappe.get_doc("Hotspot Session", session_name)
    if session.terminate_cause and session.terminate_cause.startswith(
        DEAUTH_PENDING_PREFIX
    ):
        return _success("Deauth already queued", session_id=session.session_id)

    now = now_datetime()
    session.session_status = "Terminated"
    session.stop_time = now
    if not flt(session.total_mb):
        session.total_mb = _to_mb(
            flt(session.input_octets) + flt(session.output_octets)
        )

    base_reason = (reason or "Admin deauth").strip() or "Admin deauth"
    if session.mac_address or session.ip_address:
        session.terminate_cause = f"{DEAUTH_PENDING_PREFIX}{base_reason}"
    else:
        session.terminate_cause = base_reason

    session.save(ignore_permissions=True)
    voucher_consumed = False
    if session.voucher:
        voucher = frappe.get_doc("Hotspot Voucher", session.voucher)
        voucher_consumed = _consume_voucher_on_termination(voucher)
    frappe.db.commit()

    return _success(
        "Deauth queued",
        session_id=session.session_id,
        mac_address=session.mac_address,
        ip_address=session.ip_address,
        reason=base_reason,
        voucher_consumed=voucher_consumed,
    )


def _pending_deauth_actions(nas_name: str, limit: int = 20) -> list[dict[str, Any]]:
    """Sessions waiting for a router-side disconnect, filtered to one NAS."""
    limit = max(1, min(cint(limit) or 20, 100))
    rows = frappe.get_all(
        "Hotspot Session",
        filters={"terminate_cause": ("like", f"{DEAUTH_PENDING_PREFIX}%")},
        fields=[
            "name",
            "session_id",
            "session_status",
            "terminate_cause",
            "ip_address",
            "mac_address",
            "nas_device",
            "stop_time",
        ],
        order_by="modified asc",
        limit=limit,
        ignore_permissions=True,
    )

    actions = []
    for row in rows:
        # If the session is bound to a specific NAS, only that NAS may act on it.
        if row.get("nas_device") and row.get("nas_device") != nas_name:
            continue

        reason = (row.get("terminate_cause") or "").replace(DEAUTH_PENDING_PREFIX, "", 1)
        actions.append(
            {
                "action_id": row.get("session_id"),
                "session_id": row.get("session_id"),
                "ip_address": row.get("ip_address"),
                "mac_address": row.get("mac_address"),
                "reason": reason or "Session ended",
                "stop_time": row.get("stop_time"),
            }
        )
    return actions


@frappe.whitelist(allow_guest=True)
def pull_disconnect_actions(
    nas_identifier: str, secret: str, limit: int = 20
) -> dict[str, Any]:
    """
    Pull pending disconnect actions (deauth queue) for router-side agent.
    Use with a NAS shared secret to avoid exposing control commands publicly.
    """
    nas_doc, error = _validate_nas_access(nas_identifier, secret)
    if error:
        return error

    actions = _pending_deauth_actions(nas_doc.name, limit)
    return _success("Disconnect actions fetched", actions=actions, count=len(actions))


@frappe.whitelist(allow_guest=True)
def acknowledge_disconnect_action(
    session_id: str,
    nas_identifier: str,
    secret: str,
    result: str | None = "ok",
    note: str | None = None,
) -> dict[str, Any]:
    """
    Acknowledge that router processed a disconnect action.
    Removes DEAUTH_PENDING marker so the action is not sent again.
    """
    nas_doc, error = _validate_nas_access(nas_identifier, secret)
    if error:
        return error

    session_id = (session_id or "").strip()
    if not session_id:
        return _error("session_id is required", "MISSING_SESSION")

    session_name = frappe.db.get_value(
        "Hotspot Session", {"session_id": session_id}, "name"
    )
    if not session_name:
        return _success("Session already removed", session_id=session_id)

    session = frappe.get_doc("Hotspot Session", session_name)
    if session.nas_device and session.nas_device != nas_doc.name:
        return _error("Session belongs to another NAS device", "NAS_MISMATCH")

    terminate_cause = (session.terminate_cause or "").strip()
    if terminate_cause.startswith(DEAUTH_PENDING_PREFIX):
        base = terminate_cause[len(DEAUTH_PENDING_PREFIX) :].strip() or "Session ended"
        status = (result or "ok").strip().lower()
        suffix = "router deauth ok" if status == "ok" else f"router deauth {status}"
        if note:
            suffix = f"{suffix}: {note.strip()}"
        session.terminate_cause = f"{base} ({suffix})"
        session.save(ignore_permissions=True)
        frappe.db.commit()
        return _success("Disconnect action acknowledged", session_id=session_id)

    return _success("No pending disconnect action", session_id=session_id)


@frappe.whitelist()
def seed_dummy_packages() -> dict[str, Any]:
    """Create or update starter packages for quick portal testing."""
    result = ensure_default_hotspot_plans()
    return _success("Dummy packages seeded", **result)


@frappe.whitelist(allow_guest=True)
def sync_session_usage(
    nas_identifier: str,
    secret: str,
    usage_data: str,
) -> dict[str, Any]:
    """
    Sync data usage (upload/download octets) for active clients from the router.
    `usage_data` must be a JSON array of objects:
    [
            {"mac_address": "aa:bb:cc:dd:ee:ff", "input_octets": 12345, "output_octets": 67890},
            ...
    ]
    """
    nas_doc, error = _validate_nas_access(nas_identifier, secret)
    if error:
        return error

    if not usage_data:
        return _error("usage_data is required", "MISSING_USAGE_DATA")

    try:
        records = frappe.parse_json(usage_data)
    except Exception as e:
        return _error(f"Invalid usage_data JSON: {e}", "INVALID_JSON")

    if not isinstance(records, list):
        return _error("usage_data must be a JSON array", "INVALID_FORMAT")

    updated_count = 0
    for rec in records:
        mac = _normalize_mac(rec.get("mac_address"))
        if not mac:
            continue

        # Find the open session for this MAC on this NAS (or one with no NAS
        # recorded). A filter value of None inside "in" cannot work: SQL's
        # NULL never matches IN, so a session opened without a nas_device was
        # skipped and its usage never recorded.
        sessions = frappe.get_all(
            "Hotspot Session",
            filters=[
                ["mac_address", "=", mac],
                ["session_status", "=", "Open"],
            ],
            fields=[
                "name",
                "voucher",
                "nas_device",
                "input_octets",
                "output_octets",
                "ip_address",
                "customer",
            ],
            limit=5,
            order_by="creation desc",
            ignore_permissions=True,
        )
        sessions = [
            row
            for row in sessions
            if not row.get("nas_device") or row.get("nas_device") == nas_doc.name
        ][:1]
        if not sessions:
            # ZOMBIE HUNTER: The router reported a MAC, but Frappe ignored it because it's expired.
            # We must actively force them back onto the router's Hit List to kill them!
            recent_sessions = frappe.get_all(
                "Hotspot Session",
                filters=[["mac_address", "=", mac]],
                fields=["name", "terminate_cause"],
                order_by="creation desc",
                limit=1,
                ignore_permissions=True,
            )
            if recent_sessions:
                z_session = frappe.get_doc("Hotspot Session", recent_sessions[0].name)
                # Force the DEAUTH_PENDING flag so the router pulls it and kills it!
                if not z_session.terminate_cause or not z_session.terminate_cause.startswith(DEAUTH_PENDING_PREFIX):
                    z_session.terminate_cause = f"{DEAUTH_PENDING_PREFIX}Zombie Session"
                    z_session.save(ignore_permissions=True)
                    frappe.db.commit()
            continue

        session_name = sessions[0]["name"]
        session_doc = sessions[0]

        # Auto-populate NAS device link if it was missing/unset
        nas_device = session_doc.get("nas_device") or nas_doc.name

        # Calculate session traffic fields
        input_octets = flt(rec.get("input_octets") or 0)
        output_octets = flt(rec.get("output_octets") or 0)

        # Check if router counters have reset or overflowed (shrunk below database level)
        if input_octets < flt(
            session_doc.get("input_octets") or 0
        ) or output_octets < flt(session_doc.get("output_octets") or 0):
            # Counters have shrunk! This is a reset/overflow.
            # Close the old session
            old_session = frappe.get_doc("Hotspot Session", session_name)
            old_session.session_status = "Closed"
            old_session.stop_time = now_datetime()
            old_session.save(ignore_permissions=True)

            # Create a brand new session for the fresh counters
            new_session = frappe.new_doc("Hotspot Session")
            new_session.session_id = f"HS-{secrets.token_hex(6).upper()}"
            new_session.session_status = "Open"
            new_session.voucher = session_doc.get("voucher")
            new_session.customer = session_doc.get("customer")
            new_session.nas_device = nas_device
            new_session.mac_address = mac
            new_session.ip_address = session_doc.get("ip_address")
            new_session.start_time = now_datetime()
            new_session.input_octets = input_octets
            new_session.output_octets = output_octets
            new_session.total_mb = _to_mb(input_octets + output_octets)
            new_session.insert(ignore_permissions=True)

            target_session_name = new_session.name
            target_total_mb = new_session.total_mb
        else:
            # Normal case: update existing session
            total_mb = _to_mb(input_octets + output_octets)
            frappe.db.set_value(
                "Hotspot Session",
                session_name,
                {
                    "nas_device": nas_device,
                    "input_octets": input_octets,
                    "output_octets": output_octets,
                    "total_mb": total_mb,
                },
                update_modified=False,
            )
            target_session_name = session_name
            target_total_mb = total_mb

        # Also update the parent Hotspot Voucher immediately in real-time
        voucher_name = session_doc.get("voucher")
        if voucher_name:
            # Sum data used across all sessions of this voucher
            voucher_sessions = frappe.get_all(
                "Hotspot Session",
                filters={"voucher": voucher_name},
                fields=["name", "total_mb"],
                ignore_permissions=True,
            )
            total_voucher_mb = 0.0
            for vs in voucher_sessions:
                if vs["name"] == target_session_name:
                    total_voucher_mb += flt(target_total_mb)
                else:
                    total_voucher_mb += flt(vs.get("total_mb") or 0)

            frappe.db.set_value(
                "Hotspot Voucher",
                voucher_name,
                {
                    "data_used_mb": round(total_voucher_mb, 2),
                    "data_used_gb": round(total_voucher_mb / 1024.0, 3),
                },
                update_modified=False,
            )

        updated_count += 1

    if updated_count > 0:
        frappe.db.commit()

    return _success("Session usage synchronized", updated_sessions=updated_count)


# openNDS prints session traffic in kB: src/util.c divides the iptables byte
# counters by 1024 before printing download_this_session/upload_this_session.
# Reading those as octets made every session look 1024x smaller than it was, so
# usage sat at 0.00 MB and a voucher with a data cap could never reach it. The
# other names are plain byte counters from other producers and stay unscaled.
_COUNTER_SOURCES = {
    "upload": (
        ("upload_this_session", 1024),
        ("upload", 1),
        ("input_octets", 1),
        ("upload_bytes", 1),
    ),
    "download": (
        ("download_this_session", 1024),
        ("download", 1),
        ("output_octets", 1),
        ("download_bytes", 1),
    ),
}


def _counter_octets(client: dict[str, Any], kind: str) -> int:
    """One client's traffic in true octets, whichever counter name it uses."""
    for key, scale in _COUNTER_SOURCES[kind]:
        value = client.get(key)
        if value is None:
            continue
        return int(flt(value) * scale)
    return 0


def _router_client_map(router_clients: Any) -> dict[str, dict[str, Any]]:
    """Normalise whatever the router sent into {mac: client-dict}."""
    if not router_clients:
        return {}

    data = router_clients
    if isinstance(data, str):
        try:
            data = frappe.parse_json(data)
        except Exception:
            return {}
    if isinstance(data, list):
        return {
            _normalize_mac(item.get("mac") or item.get("mac_address")): item
            for item in data
            if isinstance(item, dict)
        }
    if not isinstance(data, dict):
        return {}

    clients = data.get("clients")
    if not isinstance(clients, dict):
        return {}
    return {mac: client for mac, client in clients.items() if isinstance(client, dict)}


def _records_from_router_state(router_clients: Any) -> list[dict[str, Any]]:
    """Turn raw ``ndsctl json`` output into usage records.

    Parsing lives here rather than in shell on the router. The previous shell
    agent assumed a specific pretty-printed layout, which would silently break
    on any format change, and it logged a sync failure on every single cycle
    because it read the response envelope wrong. Key lookups are tolerant
    because openNDS has used more than one counter name.
    """
    records = []
    for mac, client in _router_client_map(router_clients).items():
        mac = _normalize_mac(mac)
        if not mac:
            continue
        state = (client.get("state") or "").strip().lower()
        if state != "authenticated":
            continue
        records.append(
            {
                "mac_address": mac,
                "input_octets": _counter_octets(client, "upload"),
                "output_octets": _counter_octets(client, "download"),
            }
        )
    return records


@frappe.whitelist(allow_guest=True)
def router_sync(
    nas_identifier: str,
    secret: str,
    router_clients: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """One call per router cycle: upload router state, receive directives.

    The router sends its raw ``ndsctl json`` output and gets back everything it
    should do: which clients to authorize (valid voucher, reconnecting after a
    reboot), which to deauthorize, and how much usage was recorded. This
    replaces the old three-requests-per-cycle dance and keeps all openNDS
    schema knowledge on the server.
    """
    nas_doc, error = _validate_nas_access(nas_identifier, secret)
    if error:
        return error

    # A successful authenticated sync IS the heartbeat. The SSH-based task
    # only runs every few minutes and marks routers Offline when a single SSH
    # attempt fails; the agent talks to us every poll interval, so its view is
    # the authoritative one.
    frappe.db.set_value(
        "Nas Device",
        nas_doc.name,
        {"status": "Online", "last_heartbeat": now_datetime()},
        update_modified=False,
    )

    clients = _router_client_map(router_clients)

    # 1. Clients that lost their lease but still own valid access.
    authorize = []
    for mac, client in clients.items():
        state = (client.get("state") or "").strip().lower()
        if state != "preauthenticated":
            continue

        decision = restore_active_access(
            nas_identifier=nas_identifier,
            secret=secret,
            mac_address=mac,
            ip_address=client.get("ip") or client.get("ip_address"),
        )
        if not decision.get("allow"):
            continue

        authorize.append(
            {
                "action": "authorize",
                "mac_address": decision.get("mac_address") or _normalize_mac(mac),
                "minutes": cint(decision.get("session_timeout_minutes")) or 1,
                "session_id": decision.get("session_id"),
                "voucher_code": decision.get("voucher_code"),
            }
        )

    # 2. Disconnects queued by expiry, data limits or an admin kick.
    deauthorize = [
        {**action, "action": "deauthorize"}
        for action in _pending_deauth_actions(nas_doc.name, limit)
    ]

    # 3. Usage counters, which also expire vouchers that hit their data cap.
    records = _records_from_router_state(router_clients)
    usage = {"updated_sessions": 0}
    if records:
        usage = sync_session_usage(
            nas_identifier=nas_identifier,
            secret=secret,
            usage_data=frappe.as_json(records),
        )

    # Counts are returned so the router agent can iterate with indexed access
    # instead of needing a JSON array parser in shell.
    return _success(
        "Router sync complete",
        authorize=authorize,
        authorize_count=len(authorize),
        deauthorize=deauthorize,
        deauthorize_count=len(deauthorize),
        updated_sessions=cint(usage.get("updated_sessions")),
        client_count=len(clients),
    )


@frappe.whitelist(allow_guest=True)
def get_random_active_ad(
    mac_address: str | None = None,
    placement: str | None = None,
    device_token: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Return an ad for a placement using priority + fair rotation.

    Placement is one of ``Pre-connect``, ``Mid-session`` or ``End-of-session``.
    Campaign dates, remaining views, priority and delivery pace are all
    respected. When no paid ad is eligible the portal falls back to the house
    message so a gate is never blocked by empty inventory.
    """
    mac_address = _normalize_mac(mac_address)
    device_token = _normalize_token(device_token)
    placement = (placement or AD_PLACEMENT_PRE).strip() or AD_PLACEMENT_PRE

    if placement == AD_PLACEMENT_PRE and mac_address:
        free_plan, today_voucher = _get_free_plan_usage(
            mac_address, ["max_slices_per_day"], device_token=device_token
        )
        if free_plan:
            max_slices = cint(free_plan.get("max_slices_per_day")) or 1
            if today_voucher and (
                cint(today_voucher.ad_slices_used) >= max_slices
                or today_voucher.status == "Expired"
            ):
                # A closed voucher is reusable while slices remain; only stop
                # the guest when the daily allowance is truly exhausted.
                if cint(today_voucher.ad_slices_used) >= max_slices:
                    return _error(
                        frappe._(
                            "You have reached your daily limit of free access today. Please buy a package to continue!"
                        ),
                        "FREE_LIMIT_REACHED",
                    )

    session = None
    if session_id:
        row = frappe.get_all(
            "Hotspot Session",
            filters={"session_id": session_id},
            fields=[
                "name",
                "session_id",
                "voucher",
                "mac_address",
                "device_token",
                "last_ad",
                "gate_state",
            ],
            limit=1,
            ignore_permissions=True,
        )
        session = row[0] if row else None
    elif mac_address or device_token:
        rows = _device_open_sessions(
            mac_address, device_token, fields=["name", "session_id", "voucher", "last_ad"]
        )
        session = rows[0] if rows else None

    ad = _select_rotation_ad(placement, mac_address, device_token, session)
    if not ad:
        return {"ok": True, "ad": _fallback_ad(placement)}

    return {
        "ok": True,
        "ad": _ad_payload(ad, placement),
        "session_id": (session or {}).get("session_id"),
    }


@frappe.whitelist(allow_guest=True)
def check_free_slice_status(mac_address: str) -> dict[str, Any]:
    """
    Checks the current daily free tier progress for a MAC address.
    """
    mac_address = _normalize_mac(mac_address)
    if not mac_address:
        return _error("MAC address is required", "MISSING_MAC")

    plan_doc, voucher = _get_free_plan_usage(
        mac_address, ["validity_value", "validity_unit", "max_slices_per_day"]
    )
    if not plan_doc:
        return {
            "ok": True,
            "allowed": False,
            "reason": "NO_FREE_PLAN",
            "message": frappe._("No free plan is currently active."),
        }

    voucher_row = [voucher] if voucher else []
    max_slices = cint(plan_doc.get("max_slices_per_day")) or 1

    if not voucher_row:
        return {
            "ok": True,
            "allowed": True,
            "ad_slices_used": 0,
            "max_slices_per_day": max_slices,
            "slice_duration_val": cint(plan_doc.get("validity_value")) or 15,
            "slice_duration_unit": plan_doc.get("validity_unit") or "Minutes",
        }

    slices_used = cint(voucher_row[0].get("ad_slices_used") or 0)
    is_expired = voucher_row[0].get("status") == "Expired"
    allowed = bool(slices_used < max_slices and not is_expired)

    return {
        "ok": True,
        "allowed": allowed,
        "ad_slices_used": slices_used,
        "max_slices_per_day": max_slices,
        "slice_duration_val": cint(plan_doc.get("validity_value")) or 15,
        "slice_duration_unit": plan_doc.get("validity_unit") or "Minutes",
        "reason": "LIMIT_REACHED" if not allowed else "PROGRESS",
    }


@frappe.whitelist(allow_guest=True)
def get_pending_free_gate(
    mac_address: str | None = None,
    device_token: str | None = None,
    session_id: str | None = None,
    voucher_code: str | None = None,
) -> dict[str, Any]:
    """Tell the portal whether a free session is currently behind an ad gate."""
    mac_address = _normalize_mac(mac_address)
    device_token = _normalize_token(device_token)

    def _payload(stage: str, voucher, session_row, plan) -> dict[str, Any]:
        placement = {
            GATE_STAGE_START: AD_PLACEMENT_PRE,
            GATE_STAGE_MID: AD_PLACEMENT_MID,
            GATE_STAGE_END: AD_PLACEMENT_END,
        }[stage]
        return {
            "ok": True,
            "pending": True,
            "gate_stage": stage,
            "placement": placement,
            "voucher_code": getattr(voucher, "voucher_code", None)
            or (session_row or {}).get("voucher_code"),
            "session_id": (session_row or {}).get("session_id"),
            "plan": getattr(voucher, "plan", None),
            "ad_gate_mid": cint(getattr(plan, "ad_gate_mid", 0)) if plan else 0,
            "ad_gate_end": cint(getattr(plan, "ad_gate_end", 0)) if plan else 0,
        }

    # An open session paused at the middle gate.
    open_sessions = _device_open_sessions(mac_address, device_token)
    if not open_sessions and session_id:
        rows = frappe.get_all(
            "Hotspot Session",
            filters={"session_id": session_id, "session_status": "Open"},
            fields=[
                "name",
                "session_id",
                "voucher",
                "session_status",
                "mac_address",
                "device_token",
                "gate_state",
                "mid_ad_seen",
                "mid_gate_due",
                "end_ad_seen",
                "end_gate_due",
            ],
            limit=1,
            ignore_permissions=True,
        )
        open_sessions = rows

    for row in open_sessions:
        if _session_pending_gate(row) != GATE_STAGE_MID:
            continue
        voucher_doc = frappe.get_doc("Hotspot Voucher", row["voucher"]) if row.get("voucher") else None
        plan_doc = _get_plan(voucher_doc.plan) if voucher_doc else None
        return _payload(GATE_STAGE_MID, voucher_doc, row, plan_doc)

    # A fresh voucher whose start ad has not been watched yet.
    voucher_doc = None
    if voucher_code:
        voucher_doc = _resolve_voucher((voucher_code or "").strip())
    if not voucher_doc:
        today = _get_today_free_voucher(
            mac_address,
            device_token=device_token,
            fields=["name"],
        )
        if today:
            voucher_doc = frappe.get_doc("Hotspot Voucher", today["name"])

    if voucher_doc:
        plan_doc = _get_plan(voucher_doc.plan)
        if (
            cint(plan_doc.is_free)
            and cint(plan_doc.requires_ad_view)
            and voucher_doc.status == "New"
            and cint(voucher_doc.ad_slices_used) == 0
        ):
            return _payload(GATE_STAGE_START, voucher_doc, None, plan_doc)

        latest = _latest_session_for_voucher(voucher_doc.name)
        if (
            cint(plan_doc.ad_gate_end)
            and latest
            and (latest.get("gate_state") or "") == GATE_STATE_END
            and not cint(latest.get("end_ad_seen"))
        ):
            return _payload(GATE_STAGE_END, voucher_doc, latest, plan_doc)

    return {"ok": True, "pending": False}


@frappe.whitelist(allow_guest=True)
def complete_ad_gate(
    stage: str,
    voucher_code: str | None = None,
    session_id: str | None = None,
    ad_id: str | None = None,
    mac_address: str | None = None,
    ip_address: str | None = None,
    device_token: str | None = None,
    nas_device: str | None = None,
    watched_seconds: int = 0,
) -> dict[str, Any]:
    """Record a completed start, mid or end ad and release the matching gate.

    ``watched_seconds`` is what the portal measured when the media ended. The
    portal only calls this after the ad has finished, so it is diagnostic rather
    than something the server can use to unlock early.
    """
    stage = (stage or "").strip().lower()
    if stage not in {GATE_STAGE_START, GATE_STAGE_MID, GATE_STAGE_END}:
        return _error("stage must be start, mid or end", "INVALID_GATE_STAGE")

    if ad_id and ad_id != "Fallback" and not frappe.db.exists("Hotspot Ad", ad_id):
        return _error("Unknown ad", "INVALID_AD")

    mac_address = _normalize_mac(mac_address)
    ip_address = _normalize_ip(ip_address)
    device_token = _normalize_token(device_token)

    session_doc = None
    if session_id:
        session_name = frappe.db.get_value(
            "Hotspot Session", {"session_id": (session_id or "").strip()}, "name"
        )
        if session_name:
            session_doc = frappe.get_doc("Hotspot Session", session_name)

    voucher_doc = None
    if voucher_code:
        voucher_doc = _resolve_voucher((voucher_code or "").strip())
    if not voucher_doc and session_doc and session_doc.voucher:
        voucher_doc = frappe.get_doc("Hotspot Voucher", session_doc.voucher)
    if not voucher_doc:
        return _error("Voucher not found", "INVALID_VOUCHER")

    plan_doc = _get_plan(voucher_doc.plan)
    if not cint(plan_doc.is_free):
        return _error("Ad gates only apply to free plans", "NOT_FREE_PLAN")

    placement = {
        GATE_STAGE_START: AD_PLACEMENT_PRE,
        GATE_STAGE_MID: AD_PLACEMENT_MID,
        GATE_STAGE_END: AD_PLACEMENT_END,
    }[stage]

    if stage == GATE_STAGE_START:
        if voucher_doc.status in {"Blocked", "Used"}:
            return _error(f"Voucher is {voucher_doc.status.lower()}", "VOUCHER_NOT_USABLE")

        max_slices = cint(plan_doc.max_slices_per_day) or 1
        if cint(voucher_doc.ad_slices_used) >= max_slices:
            return _error(
                "You have already used your free access today. Come back tomorrow!"
                if max_slices <= 1
                else "You have reached your daily limit of free access.",
                "FREE_LIMIT_REACHED",
            )

        _log_ad_impression(
            ad_id,
            mac_address=mac_address,
            ip_address=ip_address,
            placement=placement,
            gate_stage=stage,
        )
        _prepare_free_slice(voucher_doc, plan_doc)
        frappe.db.commit()

        result = activate_voucher(
            voucher_code=voucher_doc.voucher_code,
            mac_address=mac_address or voucher_doc.device_mac,
            ip_address=ip_address,
            nas_device=nas_device,
            device_token=device_token,
            start_ad_seen=True,
        )
        if not result.get("ok"):
            return result
        result["gate_stage"] = stage
        result["voucher_code"] = voucher_doc.voucher_code
        result["ad_slices_used"] = voucher_doc.ad_slices_used
        result["max_slices_per_day"] = max_slices
        result["message"] = frappe._(
            "Ad watched successfully! Internet unlocked for this free session."
        )
        return result

    if not session_doc:
        return _error("Session not found", "INVALID_SESSION")

    if stage == GATE_STAGE_MID:
        if session_doc.session_status != "Open":
            return _error("Session is no longer active", "SESSION_NOT_OPEN")
        if cint(session_doc.mid_ad_seen):
            return _success(
                "Mid-session ad already completed",
                session_id=session_doc.session_id,
                voucher_code=voucher_doc.voucher_code,
                gate_stage=stage,
            )

        _log_ad_impression(
            ad_id,
            mac_address=mac_address,
            ip_address=ip_address,
            session=session_doc.name,
            placement=placement,
            gate_stage=stage,
        )
        session_doc.mid_ad_seen = 1
        session_doc.gate_state = GATE_STATE_ACTIVE
        session_doc.last_ad = ad_id if ad_id and ad_id != "Fallback" else session_doc.last_ad
        _clear_gate_deauth(session_doc)
        session_doc.save(ignore_permissions=True)
        frappe.db.commit()
        return _success(
            "Mid-session ad completed. Reconnecting...",
            session_id=session_doc.session_id,
            voucher_code=voucher_doc.voucher_code,
            gate_stage=stage,
        )

    # End gate.
    if cint(session_doc.end_ad_seen):
        return _success(
            "End-of-session ad already completed",
            session_id=session_doc.session_id,
            voucher_code=voucher_doc.voucher_code,
            gate_stage=stage,
        )

    _log_ad_impression(
        ad_id,
        mac_address=mac_address,
        ip_address=ip_address,
        session=session_doc.name,
        placement=placement,
        gate_stage=stage,
    )
    session_doc.end_ad_seen = 1
    session_doc.gate_state = GATE_STATE_COMPLETE
    session_doc.last_ad = ad_id if ad_id and ad_id != "Fallback" else session_doc.last_ad
    session_doc.save(ignore_permissions=True)
    frappe.db.commit()
    return _success(
        "End-of-session ad completed.",
        session_id=session_doc.session_id,
        voucher_code=voucher_doc.voucher_code,
        gate_stage=stage,
    )


@frappe.whitelist(allow_guest=True)
def log_ad_view_and_claim_slice(
    mac_address: str,
    ad_id: str,
    ip_address: str | None = None,
    nas_device: str | None = None,
    device_token: str | None = None,
    voucher_code: str | None = None,
    stage: str | None = None,
) -> dict[str, Any]:
    """Backwards-compatible alias for completing the start gate."""
    return complete_ad_gate(
        stage=stage or GATE_STAGE_START,
        voucher_code=voucher_code,
        ad_id=ad_id,
        mac_address=mac_address,
        ip_address=ip_address,
        device_token=device_token,
        nas_device=nas_device,
    )


def _transfer_token_hash(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def _transfer_qr_data_uri(value: str) -> str:
    try:
        import base64
        import io

        from pyqrcode import create as qrcreate

        stream = io.BytesIO()
        qrcreate(value).svg(stream, scale=5, quiet_zone=1)
        return "data:image/svg+xml;base64," + base64.b64encode(stream.getvalue()).decode()
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Could not render session transfer QR")
        return ""


@frappe.whitelist(allow_guest=True)
def create_session_transfer(
    session_id: str,
    device_token: str | None = None,
) -> dict[str, Any]:
    """Create a one-time QR transfer for a paid session.

    Free sessions stay device-locked. Each paid session may be transferred once;
    the token is short-lived and only its hash is stored.
    """
    session_id = (session_id or "").strip()
    if not session_id:
        return _error("session_id is required", "MISSING_SESSION")

    session_name = frappe.db.get_value(
        "Hotspot Session", {"session_id": session_id}, "name"
    )
    if not session_name:
        return _error("Session not found", "INVALID_SESSION")

    session = frappe.get_doc("Hotspot Session", session_name)
    if session.session_status != "Open":
        return _error("This session is no longer active", "SESSION_NOT_OPEN")

    voucher = frappe.get_doc("Hotspot Voucher", session.voucher)
    plan_doc = _get_plan(voucher.plan)
    if cint(plan_doc.is_free):
        return _error(
            "Free sessions cannot be transferred. Buy a paid package to transfer.",
            "TRANSFER_PAID_ONLY",
        )

    existing = frappe.db.exists(
        "Hotspot Session Transfer",
        {"source_session": session.name, "status": ["in", ["Pending", "Used"]]},
    )
    if existing:
        return _error("This session has already been transferred or has a pending transfer.", "TRANSFER_LIMIT")

    token = secrets.token_urlsafe(24)
    now = now_datetime()
    transfer = frappe.new_doc("Hotspot Session Transfer")
    transfer.transfer_id = f"TR-{secrets.token_hex(6).upper()}"
    transfer.status = "Pending"
    transfer.voucher = voucher.name
    transfer.source_session = session.name
    transfer.token_hash = _transfer_token_hash(token)
    transfer.expires_on = add_to_date(now, minutes=5)
    transfer.created_from_mac = session.mac_address
    transfer.insert(ignore_permissions=True)
    frappe.db.commit()

    transfer_url = get_url(f"/hotspot/login?transfer_token={quote(token, safe='')}")
    return _success(
        "Transfer code created",
        transfer_id=transfer.transfer_id,
        transfer_url=transfer_url,
        qr_data_uri=_transfer_qr_data_uri(transfer_url),
        expires_on=transfer.expires_on,
    )


@frappe.whitelist(allow_guest=True)
def redeem_session_transfer(
    token: str,
    mac_address: str | None = None,
    ip_address: str | None = None,
    device_token: str | None = None,
    nas_device: str | None = None,
) -> dict[str, Any]:
    """Redeem a QR transfer on the new device and move the paid session to it."""
    token = (token or "").strip()
    mac_address = _normalize_mac(mac_address)
    ip_address = _normalize_ip(ip_address)
    device_token = _normalize_token(device_token)

    if not token:
        return _error("Transfer code is required", "MISSING_TRANSFER_TOKEN")
    if not mac_address and not device_token:
        return _error(
            "Connect to the hotspot WiFi before scanning the transfer code.",
            "MISSING_MAC",
        )

    transfer_name = frappe.db.get_value(
        "Hotspot Session Transfer", {"token_hash": _transfer_token_hash(token)}, "name"
    )
    if not transfer_name:
        return _error("Transfer code is invalid", "INVALID_TRANSFER_TOKEN")

    transfer = frappe.get_doc("Hotspot Session Transfer", transfer_name)
    if transfer.status != "Pending":
        return _error(f"Transfer code is already {transfer.status.lower()}", "TRANSFER_NOT_PENDING")
    if get_datetime(transfer.expires_on) <= now_datetime():
        transfer.status = "Expired"
        transfer.save(ignore_permissions=True)
        frappe.db.commit()
        return _error("Transfer code has expired. Create a new one.", "TRANSFER_EXPIRED")

    # The new device must not already own a session.
    existing_device_sessions = _device_open_sessions(mac_address, device_token)
    if existing_device_sessions:
        return _error(
            "This device already has an active session. Log out first.",
            "ALREADY_CONNECTED",
        )

    voucher = frappe.get_doc("Hotspot Voucher", transfer.voucher)
    plan_doc = _get_plan(voucher.plan)
    if cint(plan_doc.is_free):
        transfer.status = "Cancelled"
        transfer.save(ignore_permissions=True)
        frappe.db.commit()
        return _error("Free sessions cannot be transferred.", "TRANSFER_PAID_ONLY")

    if voucher.status in {"Blocked", "Expired", "Used"}:
        return _error(f"Voucher is {voucher.status.lower()}", "VOUCHER_NOT_USABLE")

    source_session = frappe.get_doc("Hotspot Session", transfer.source_session)
    now = now_datetime()

    if source_session.session_status == "Open":
        source_session.session_status = "Transferred"
        source_session.stop_time = now
        if not flt(source_session.total_mb):
            source_session.total_mb = _to_mb(
                flt(source_session.input_octets) + flt(source_session.output_octets)
            )
        if source_session.mac_address or source_session.ip_address:
            source_session.terminate_cause = f"{DEAUTH_PENDING_PREFIX}Session transferred"
        source_session.save(ignore_permissions=True)

    resolved_nas = _resolve_nas_device(nas_device) or voucher.last_nas
    voucher.device_mac = mac_address or voucher.device_mac
    voucher.device_token = device_token or voucher.device_token
    if ip_address:
        voucher.ip_address = ip_address
    if resolved_nas:
        voucher.last_nas = resolved_nas
    voucher.save(ignore_permissions=True)

    new_session = frappe.new_doc("Hotspot Session")
    new_session.session_id = f"HS-{secrets.token_hex(6).upper()}"
    new_session.session_status = "Open"
    new_session.voucher = voucher.name
    new_session.customer = voucher.customer
    new_session.nas_device = resolved_nas
    new_session.mac_address = voucher.device_mac
    new_session.device_token = voucher.device_token
    new_session.ip_address = voucher.ip_address
    new_session.start_time = now
    new_session.gate_state = GATE_STATE_ACTIVE
    new_session.start_ad_seen = 1
    new_session.insert(ignore_permissions=True)

    transfer.status = "Used"
    transfer.used_on = now
    transfer.to_mac = mac_address
    transfer.to_ip = ip_address
    transfer.to_device_token = device_token
    transfer.save(ignore_permissions=True)
    frappe.db.commit()

    _push_wireguard_authentication(
        nas_device=resolved_nas,
        mac_address=voucher.device_mac,
        session_minutes=_remaining_session_minutes(voucher.expires_on) or 1,
        voucher_code=voucher.voucher_code,
    )

    return _success(
        "Session transferred. You are now connected on this device.",
        session_id=new_session.session_id,
        voucher_code=voucher.voucher_code,
        expires_on=voucher.expires_on,
        mac_address=voucher.device_mac,
    )


@frappe.whitelist(allow_guest=True)
def get_advertiser_dashboard(advertiser_email: str) -> dict[str, Any]:
    """
    Returns all ad assets and view log metrics for the advertiser's dashboard.
    """
    advertiser_email = (advertiser_email or "").strip().lower()
    if not advertiser_email:
        return _error("Advertiser email is required", "MISSING_EMAIL")

    ads = frappe.get_all(
        "Hotspot Ad",
        filters={"advertiser_email": advertiser_email},
        fields=[
            "name",
            "title",
            "ad_type",
            "ad_text",
            "video_file",
            "image_file",
            "cta_url",
            "cta_label",
            "status",
            "views_limit",
            "views_count",
        ],
        ignore_permissions=True,
        order_by="creation desc",
    )

    for ad in ads:
        ad["images"] = _ad_image_urls(ad)

    total_views = sum(cint(ad.get("views_count") or 0) for ad in ads)

    from frappe.utils import add_days, getdate

    last_7_days = {}
    for i in range(7):
        day = getdate(add_days(now_datetime(), -i))
        last_7_days[str(day)] = 0

    ad_names = [ad["name"] for ad in ads]
    if ad_names:
        logs = frappe.get_all(
            "Hotspot Ad View Log",
            filters={
                "ad": ("in", ad_names),
                "viewed_on": (">=", add_days(now_datetime(), -7)),
            },
            fields=["viewed_on"],
            ignore_permissions=True,
        )
        for log in logs:
            day_str = str(getdate(log["viewed_on"]))
            if day_str in last_7_days:
                last_7_days[day_str] += 1

    chart_data = [{"date": k, "views": v} for k, v in sorted(last_7_days.items())]

    return {
        "ok": True,
        "ads": ads,
        "total_ads": len(ads),
        "total_views": total_views,
        "chart_data": chart_data,
    }


@frappe.whitelist(allow_guest=True)
def create_advertiser_ad(
    advertiser_email: str,
    title: str,
    ad_type: str,
    cta_url: str | None = None,
    cta_label: str | None = None,
    ad_text: str | None = None,
    video_file: str | None = None,
    image_file: str | None = None,
    image_urls: str | None = None,
    views_limit: int = 1000,
) -> dict[str, Any]:
    """
    Submit a new Ad asset for approval.

    ``image_urls`` is a JSON list of already-uploaded image URLs; it is what
    makes a real carousel. ``image_file`` remains the single-banner shortcut.
    """
    advertiser_email = (advertiser_email or "").strip().lower()
    title = (title or "").strip()
    ad_type = (ad_type or "").strip()

    if not (advertiser_email and title and ad_type):
        return _error("Email, Title, and Ad Type are required fields", "MISSING_FIELDS")

    if ad_type not in {"Video", "Image Carousel", "Text"}:
        return _error("Unknown ad type", "INVALID_AD_TYPE")

    try:
        slides = json.loads(image_urls) if image_urls else []
    except (TypeError, ValueError):
        return _error("Image list is invalid", "INVALID_IMAGES")
    slides = [url for url in slides if isinstance(url, str) and url.strip()]

    if ad_type == "Video" and not video_file:
        return _error("Upload a video for a video ad", "MISSING_MEDIA")
    if ad_type == "Image Carousel" and not slides and not image_file:
        return _error("Upload at least one image for a carousel ad", "MISSING_MEDIA")
    if ad_type == "Text" and not (ad_text or "").strip():
        return _error("Write the ad text for a text ad", "MISSING_AD_TEXT")

    exists = frappe.db.exists("Hotspot Ad", {"title": title})
    if exists:
        return _error(
            "An ad with this title already exists. Please choose a different title.",
            "DUPLICATE_TITLE",
        )

    ad = frappe.new_doc("Hotspot Ad")
    ad.advertiser_email = advertiser_email
    ad.title = title
    ad.ad_type = ad_type
    ad.ad_text = (ad_text or "").strip()
    ad.cta_url = cta_url
    ad.cta_label = (cta_label or "").strip() or frappe._("Learn more")
    ad.video_file = video_file
    ad.image_file = image_file or (slides[0] if slides else None)
    for url in slides:
        ad.append("carousel", {"image": url})
    ad.status = "Pending Approval"
    ad.views_limit = cint(views_limit) or 1000
    ad.views_count = 0
    ad.insert(ignore_permissions=True)
    frappe.db.commit()

    return {
        "ok": True,
        "message": frappe._("Ad submitted successfully and is pending admin approval!"),
        "ad": ad.name,
    }


@frappe.whitelist(allow_guest=True)
def upload_ad_media(file_name: str, file_data: str) -> dict[str, Any]:
    """
    Saves base64 media file to the public files folder and returns its URL.
    """
    import base64
    from frappe.utils.file_manager import save_file

    if "," in file_data:
        file_data = file_data.split(",")[1]

    decoded_data = base64.b64decode(file_data)

    file_doc = save_file(
        fname=file_name, content=decoded_data, dt="Hotspot Ad", dn="Temp", is_private=0
    )

    return {"ok": True, "file_url": file_doc.file_url}


@frappe.whitelist(allow_guest=True)
def register_advertiser(email: str, password: str) -> dict[str, Any]:
    """
    Registers a new advertiser as a secure Frappe User.
    """
    email = (email or "").strip().lower()
    password = (password or "").strip()

    if not (email and password):
        return {"ok": False, "message": frappe._("Email and password are required")}

    if frappe.db.exists("User", email):
        return {
            "ok": False,
            "message": frappe._(
                "This email address is already registered. Please sign in."
            ),
        }

    try:
        user = frappe.new_doc("User")
        user.email = email
        user.first_name = email.split("@")[0]
        user.send_welcome_email = 0
        user.new_password = password
        user.insert(ignore_permissions=True)
        frappe.db.commit()
        return {"ok": True, "message": frappe._("Registration successful!")}
    except Exception as e:
        frappe.log_error(frappe.get_traceback(), "Register Advertiser Failed")
        return {"ok": False, "message": str(e)}


@frappe.whitelist(allow_guest=True)
def login_advertiser(email: str, password: str) -> dict[str, Any]:
    """
    Secures advertiser dashboard login by verifying passwords natively.
    """
    from frappe.utils.password import check_password as verify_pw

    email = (email or "").strip().lower()
    password = (password or "").strip()

    if not (email and password):
        return {"ok": False, "message": frappe._("Email and password are required")}

    if not frappe.db.exists("User", email):
        return {
            "ok": False,
            "message": frappe._("Email not found. Please register first."),
        }

    try:
        verify_pw(email, password)
        return {"ok": True, "message": frappe._("Login successful!")}
    except frappe.AuthenticationError:
        return {"ok": False, "message": frappe._("Invalid email or password.")}
    except Exception:
        frappe.log_error(frappe.get_traceback(), "Login Advertiser Failed")
        return {
            "ok": False,
            "message": frappe._("An error occurred during authentication."),
        }

import frappe
from frappe import _
from frappe.utils import getdate, date_diff, add_days, flt, nowdate

# The report base is the moment a voucher is activated, so a freshly generated
# voucher counts as revenue the same day it is created. The batch and customer
# filters are optional.


def execute(filters=None):
    filters = filters or {}
    from_date = getdate(filters.get("from_date"))
    to_date = getdate(filters.get("to_date"))
    batch_filter = filters.get("batch")
    customer_filter = filters.get("customer")
    plan_filter = filters.get("plan")
    include_complimentary = filters.get("include_complimentary")

    # ── Build WHERE clause ──────────────────────────────────────────────────────
    conditions = [
        "v.activated_on >= %(from_date)s",
        "v.activated_on < %(to_date_exclusive)s",
    ]
    query_params = {
        "from_date": from_date,
        "to_date_exclusive": add_days(to_date, 1),
    }

    if batch_filter:
        conditions.append("v.batch = %(batch)s")
        query_params["batch"] = batch_filter

    if customer_filter:
        conditions.append("v.customer = %(customer)s")
        query_params["customer"] = customer_filter

    if plan_filter:
        conditions.append("v.plan = %(plan)s")
        query_params["plan"] = plan_filter

    if not include_complimentary:
        conditions.append("IFNULL(v.is_complimentary, 0) = 0")

    # Always exclude Blocked vouchers - a blocked code is never a sale.
    conditions.append("v.status != 'Blocked'")

    where = " AND ".join(conditions)

    # ── Fetch voucher rows with plan price ──────────────────────────────────────
    rows = frappe.db.sql(
        f"""
        SELECT
            DATE(v.activated_on)    AS date,
            v.batch,
            v.customer,
            v.plan,
            COUNT(v.name)               AS total_vouchers,
            SUM(IFNULL(p.price, 0))     AS total_revenue,
            MAX(IFNULL(v.data_limit_mb, 0)) AS data_limit_mb,
            SUM(IFNULL(v.data_used_mb, 0))  AS data_used_mb
        FROM `tabHotspot Voucher` v
        LEFT JOIN `tabHotspot Plan` p ON p.name = v.plan
        WHERE {where}
        GROUP BY DATE(v.activated_on), v.batch, v.customer, v.plan
        ORDER BY date DESC, v.plan ASC
        """,
        query_params,
        as_dict=True,
    )

    # ── Compute KPI summary values ──────────────────────────────────────────────
    # Every voucher activated = a sale. Revenue = sum of all plan prices at
    # activation time, so a voucher generated today is revenue today.
    total_vouchers = sum(r.total_vouchers for r in rows)
    total_revenue = sum(flt(r.total_revenue) for r in rows)
    days_in_range = max(date_diff(to_date, from_date) + 1, 1)
    avg_per_day = total_revenue / days_in_range

    report_summary = [
        {
            "value": total_vouchers,
            "label": _("Total Vouchers Activated"),
            "datatype": "Int",
            "indicator": "blue",
        },
        {
            "value": total_revenue,
            "label": _("Total Revenue (TSh)"),
            "datatype": "Currency",
            "indicator": "green",
        },
        {
            "value": round(avg_per_day, 0),
            "label": _("Avg Revenue / Day"),
            "datatype": "Currency",
            "indicator": "green",
        },
    ]

    # ── Columns ──────────────────────────────────────────────────────────────────
    columns = [
        {
            "fieldname": "date",
            "label": _("Date"),
            "fieldtype": "Date",
            "width": 110,
        },
        {
            "fieldname": "batch",
            "label": _("Batch"),
            "fieldtype": "Data",
            "width": 160,
        },
        {
            "fieldname": "customer",
            "label": _("Customer"),
            "fieldtype": "Data",
            "width": 200,
        },
        {
            "fieldname": "plan",
            "label": _("Plan"),
            "fieldtype": "Link",
            "options": "Hotspot Plan",
            "width": 180,
        },
        {
            "fieldname": "data_limit_mb",
            "label": _("Data Plan (MB)"),
            "fieldtype": "Float",
            "width": 140,
        },
        {
            "fieldname": "data_used_mb",
            "label": _("Data Used (MB)"),
            "fieldtype": "Float",
            "width": 140,
        },
        {
            "fieldname": "total_vouchers",
            "label": _("Vouchers Activated"),
            "fieldtype": "Int",
            "width": 150,
        },
        {
            "fieldname": "total_revenue",
            "label": _("Revenue (TSh)"),
            "fieldtype": "Currency",
            "width": 180,
        },
    ]

    # ── Format rows for display ──────────────────────────────────────────────────
    data = [
        {
            "date": r.date,
            "batch": r.batch or "",
            "customer": r.customer or "",
            "plan": r.plan,
            "data_limit_mb": flt(r.data_limit_mb),
            "data_used_mb": round(flt(r.data_used_mb), 2),
            "total_vouchers": r.total_vouchers,
            "total_revenue": r.total_revenue,
        }
        for r in rows
    ]

    # ── Totals row at the bottom ─────────────────────────────────────────────────
    if data:
        data.append({
            "date": _("TOTAL"),
            "batch": "",
            "customer": "",
            "plan": "",
            "total_vouchers": total_vouchers,
            "total_revenue": total_revenue,
            "bold": 1,
        })

    return columns, data, None, None, report_summary

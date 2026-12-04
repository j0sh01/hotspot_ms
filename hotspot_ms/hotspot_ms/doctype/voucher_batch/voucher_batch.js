// Copyright (c) 2026, Sydney Kibanga and contributors
// For license information, please see license.txt

frappe.ui.form.on("Voucher Batch", {
	refresh(frm) {
		if (!frm.is_new() && frm.doc.quantity > (frm.doc.generated_count || 0)) {
			frm.add_custom_button(__("Generate Vouchers"), () => {
				frappe.call({
					method: "hotspot_ms.hotspot_ms.doctype.voucher_batch.voucher_batch.generate_vouchers_for_batch",
					args: { batch: frm.doc.name },
					freeze: true,
					callback(r) {
						if (!r.exc && r.message?.ok) {
							frappe.show_alert({
								message: __("Generated {0} vouchers", [r.message.created]),
								indicator: "green",
							});
							frm.reload_doc();
						}
					},
				});
			});
		}

		set_plan_summary(frm);
	},

	plan(frm) {
		set_plan_summary(frm);
	},

	before_save(frm) {
		const code = (frm.doc.batch_code || "").trim();
		if (code.length > 15) {
			frappe.throw(
				__(
					"Batch Code must be 15 characters or fewer. Voucher codes are PREFIX-XXXXXXXX and the portal accepts at most 24 characters."
				)
			);
		}
	},
});

function set_plan_summary(frm) {
	frm.dashboard.clear_headline();
	if (!frm.doc.plan) return;
	frappe.db.get_value(
		"Hotspot Plan",
		frm.doc.plan,
		["data_limit_mb", "validity_value", "validity_unit", "price"],
		(r) => {
			if (!r.message) return;
			const plan = r.message;
			const data = flt(plan.data_limit_mb) > 0 ? `${flt(plan.data_limit_mb)} MB` : __("Unlimited data");
			const validity = plan.validity_value
				? `${plan.validity_value} ${plan.validity_unit}`
				: "";
			frm.dashboard.set_headline(
				__("Data plan: {0}{1}", [data, validity ? ` &middot; ${validity}` : ""])
			);
		}
	);
}

// Copyright (c) 2026, Sydney Kibanga and contributors
// For license information, please see license.txt

frappe.ui.form.on("PesaPal Settings", {
	environment(frm) {
		if (frm.doc.environment === "Sandbox") {
			frm.set_value("base_url", "https://cybqa.pesapal.com/pesapalv3");
		} else if (frm.doc.environment === "Live") {
			frm.set_value("base_url", "https://pay.pesapal.com/v3");
		}
	},

	refresh(frm) {
		frm.add_custom_button(__("Register IPN"), async () => {
			await frappe.call({
				method: "hotspot_ms.api.pesapal.register_pesapal_ipn",
				freeze: true,
				freeze_message: __("Registering IPN with PesaPal..."),
			});
			frm.reload_doc();
		}, __("PesaPal"));

		frm.add_custom_button(__("Get IPNs"), async () => {
			const res = await frappe.call({
				method: "hotspot_ms.api.pesapal.get_pesapal_ipn_list",
				freeze: true,
			});
			const data = res.message && res.message.ipn_list ? res.message.ipn_list : [];
			const rows = data
				.map((row) => `${row.ipn_id || "?"} - ${row.url || "?"} - ${row.ipn_status_description || ""}`)
				.join("\n");
			frappe.msgprint({
				title: __("Registered IPN URLs"),
				message: rows ? `<pre>${frappe.utils.escape_html(rows)}</pre>` : __("No IPN URLs registered yet."),
			});
		}, __("PesaPal"));
	},
});

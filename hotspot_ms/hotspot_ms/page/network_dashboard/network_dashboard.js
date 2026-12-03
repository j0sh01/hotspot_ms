frappe.pages['network-dashboard'].on_page_load = function (wrapper) {
    // Use the native Frappe dashboard framework so this looks identical to
    // ERPNext's desk/selling/dashboard-view/Selling.
    frappe.set_route("dashboard-view", "Network");
};
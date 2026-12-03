frappe.provide("frappe.dashboards.chart_sources");

frappe.dashboards.chart_sources["Data Used Trend"] = {
	method: "hotspot_ms.hotspot_ms.page.network_dashboard.network_dashboard.get_data_used_trend",
	filters: [],
};
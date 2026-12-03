frappe.provide("frappe.dashboards.chart_sources");

frappe.dashboards.chart_sources["Network Trend"] = {
	method: "hotspot_ms.hotspot_ms.page.network_dashboard.network_dashboard.get_network_trend",
	filters: [],
};
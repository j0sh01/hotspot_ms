// Copyright (c) 2026, Sydney Kibanga and contributors
// For license information, please see license.txt

frappe.ui.form.on("Nas Device", {
    refresh(frm) {
        if (frm.is_new()) return;

        // Defaults live on the DocType fields; nothing is written on load, so
        // simply opening a record never marks it dirty.

        // --- Buttons ---
        frm.add_custom_button(__("Copy Provisioning Command"), async () => {
            const result = await frappe.call({
                method: "hotspot_ms.hotspot_ms.doctype.nas_device.nas_device.get_provisioning_command",
                args: { name: frm.doc.name },
            });
            const msg = result.message || {};
            if (!msg.command) {
                frappe.msgprint(__("Could not build the provisioning command."));
                return;
            }

            // Two-step by default: download, print the checksum, then run.
            const dialog = new frappe.ui.Dialog({
                title: __("Provision this router"),
                fields: [
                    {
                        fieldtype: "HTML",
                        options: `${msg.warning ? `<div class="alert alert-warning">${frappe.utils.escape_html(msg.warning)}</div>` : ""}<p class="text-muted">${__(
                            "Run this on the router as root. It downloads the script to {0}, prints its SHA-256, and stops so you can review it. Then run the printed command.",
                            [frappe.utils.escape_html(msg.script_path || "/tmp/hotspot-setup.sh")]
                        )}</p>
                        <p class="text-muted">${__("Expected SHA-256")}: <code>${frappe.utils.escape_html(
                            msg.sha256 || ""
                        )}</code></p>
                        <p class="text-muted">${__(
                            "This command is valid for {0} minutes and stops working after the first download.",
                            [msg.expires_in_minutes || 30]
                        )}</p>`,
                    },
                    {
                        fieldname: "command",
                        fieldtype: "Code",
                        options: "Shell",
                        read_only: 1,
                        default: msg.command,
                    },
                    {
                        fieldtype: "Section Break",
                        label: __("Shortcut"),
                    },
                    {
                        fieldtype: "HTML",
                        options: `<p class="text-muted">${__(
                            "If you trust this portal and do not need to review the script first, this does download and run it in one step."
                        )}</p>`,
                    },
                    {
                        fieldname: "pipe_command",
                        fieldtype: "Code",
                        options: "Shell",
                        read_only: 1,
                        default: msg.pipe_command || "",
                    },
                    {
                        fieldtype: "HTML",
                        options: `<p class="text-muted">${frappe.utils.escape_html(
                            msg.secret_warning || ""
                        )}</p>`,
                    },
                ],
                size: "large",
                primary_action_label: __("Copy download command"),
                primary_action() {
                    frappe.utils.copy_to_clipboard(msg.command);
                    dialog.hide();
                    frappe.show_alert({
                        message: __("Command copied. Run it on the router."),
                        indicator: "green",
                    });
                },
                secondary_action_label: __("Copy shortcut"),
                secondary_action() {
                    frappe.utils.copy_to_clipboard(msg.pipe_command || "");
                    frappe.show_alert({
                        message: __("Shortcut copied."),
                        indicator: "green",
                    });
                },
            });
            dialog.show();
        });

        frm.add_custom_button(__("Preview Script"), async () => {
            const result = await frappe.call({
                method: "hotspot_ms.hotspot_ms.doctype.nas_device.nas_device.get_provisioning_script",
                args: { name: frm.doc.name },
            });
            const script = result.message && result.message.script;
            if (!script) {
                frappe.msgprint(__("Could not render the setup script."));
                return;
            }
            const dialog = new frappe.ui.Dialog({
                title: __("Router Setup Script"),
                fields: [{
                    fieldname: "script",
                    fieldtype: "Code",
                    options: "Shell",
                    read_only: 1,
                    default: script,
                }],
                size: "extra-large",
                primary_action_label: __("Close"),
                primary_action() {
                    dialog.hide();
                },
            });
            dialog.show();
        });

        // The tunnel has its own script and its own token: it can be applied or
        // removed without touching the openNDS router setup.
        frm.add_custom_button(__("WireGuard Tunnel"), async () => {
            let msg;
            try {
                const result = await frappe.call({
                    method: "hotspot_ms.wireguard.get_setup_command",
                    args: { name: frm.doc.name },
                });
                msg = result.message || {};
            } catch (err) {
                // The server already explains what is missing (settings off,
                // no VPN IP Address, malformed endpoint).
                return;
            }
            if (!msg.command) {
                frappe.msgprint(__("Could not build the WireGuard command."));
                return;
            }

            const dialog = new frappe.ui.Dialog({
                title: __("WireGuard tunnel for {0}", [frappe.utils.escape_html(frm.doc.name)]),
                fields: [
                    {
                        fieldtype: "HTML",
                        options: `<p class="text-muted">${__(
                            "Tunnel address {0} to {1}. Run this on the router as root; it downloads the script to {2}, prints its SHA-256 and stops so you can review it.",
                            [
                                frappe.utils.escape_html(msg.address || ""),
                                frappe.utils.escape_html(msg.endpoint || ""),
                                frappe.utils.escape_html(msg.script_path || "/tmp/wireguard-setup.sh"),
                            ]
                        )}</p>
                        <p class="text-muted">${__("Expected SHA-256")}: <code>${frappe.utils.escape_html(
                            msg.sha256 || ""
                        )}</code></p>
                        <p class="text-muted">${__(
                            "This command is valid for {0} minutes and stops working after the first download.",
                            [msg.expires_in_minutes || 30]
                        )}</p>`,
                    },
                    {
                        fieldname: "command",
                        fieldtype: "Code",
                        options: "Shell",
                        read_only: 1,
                        default: msg.command,
                    },
                    {
                        fieldname: "dry_run_command",
                        fieldtype: "Code",
                        options: "Shell",
                        label: __("Dry run (changes nothing)"),
                        read_only: 1,
                        default: msg.dry_run_command || "",
                    },
                ],
                size: "large",
                primary_action_label: __("Copy command"),
                primary_action() {
                    frappe.utils.copy_to_clipboard(msg.command);
                    dialog.hide();
                    frappe.show_alert({
                        message: __("Command copied. Run it on the router."),
                        indicator: "green",
                    });
                },
            });
            dialog.show();
        });

        frm.add_custom_button(__("Dry Run Command"), async () => {
            // The script has a real --dry-run mode that checks the router and
            // prints the plan without changing anything, so hand the operator
            // a command that runs it there instead of faking it in the browser.
            const result = await frappe.call({
                method: "hotspot_ms.hotspot_ms.doctype.nas_device.nas_device.get_provisioning_command",
                args: { name: frm.doc.name },
            });
            const msg = result.message || {};
            if (!msg.dry_run_command) {
                frappe.msgprint(__("Could not build the dry-run command."));
                return;
            }
            const dialog = new frappe.ui.Dialog({
                title: __("Dry Run (no changes applied)"),
                fields: [
                    {
                        fieldtype: "HTML",
                        options: `<p class="text-muted">${__(
                            "Run this on the router. It downloads the script, prints its SHA-256 and checks the box, but changes no configuration."
                        )}</p>`,
                    },
                    {
                        fieldname: "dry_run_command",
                        fieldtype: "Code",
                        options: "Shell",
                        read_only: 1,
                        default: msg.dry_run_command,
                    },
                ],
                size: "large",
                primary_action_label: __("Copy dry-run command"),
                primary_action() {
                    frappe.utils.copy_to_clipboard(msg.dry_run_command);
                    dialog.hide();
                    frappe.show_alert({
                        message: __("Dry-run command copied."),
                        indicator: "green",
                    });
                },
            });
            dialog.show();
        });

        frm.add_custom_button(__("Check Router"), async () => {
            const result = await frappe.call({
                method: "hotspot_ms.hotspot_ms.doctype.nas_device.nas_device.check_router",
                args: { name: frm.doc.name },
            });
            const msg = result.message || {};
            if (!msg.ok) {
                frappe.msgprint({
                    title: __("Router status"),
                    indicator: "red",
                    message: __(msg.status || "This router has never reported in."),
                });
                return;
            }
            const lines = [
                __("Status: {0}", [msg.status || "Unknown"]),
                __("Last heartbeat: {0}", [msg.last_heartbeat || "Never"]),
                __("Agent version: {0}", [msg.agent_version || "Not reported"]),
                __("Last provisioned: {0}", [msg.last_provisioned_on || "Never"]),
                __("Client count: {0}", [msg.client_count ?? "—"]),
            ].join("\n");
            frappe.msgprint({ title: __("Router status"), indicator: msg.status === "Online" ? "green" : "orange", message: lines });
        });

        frm.add_custom_button(__("Rotate Secrets"), async () => {
            if (!confirm(__("Rotate the shared secret and FAS key together? The router has to be re-provisioned."))) return;
            const result = await frappe.call({
                method: "hotspot_ms.hotspot_ms.doctype.nas_device.nas_device.rotate_secrets",
                args: { name: frm.doc.name },
            });
            if (result.message && result.message.ok) {
                frappe.msgprint({ title: __("Secrets rotated"), indicator: "green", message: __(result.message.message) });
                await frm.reload_doc();
            } else {
                frappe.msgprint(__("Could not rotate secrets."));
            }
        });
    },
});

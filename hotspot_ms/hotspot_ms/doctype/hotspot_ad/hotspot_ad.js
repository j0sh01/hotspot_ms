frappe.ui.form.on("Hotspot Ad", {
	refresh(frm) {
		if (frm.is_new()) return;
		frm.add_custom_button(__("Preview ad"), () => preview_ad(frm), __("Actions"));
	},
});

function preview_ad(frm) {
	const doc = frm.doc;
	const esc = frappe.utils.escape_html;
	const slides = (doc.carousel || [])
		.map((row) => row.image)
		.filter((url) => !!url);
	if (!slides.length && doc.image_file) slides.push(doc.image_file);

	let stage = "";
	let caption = "";
	if (doc.ad_type === "Video" && doc.video_file) {
		stage = `<video id="hs-ad-preview-video" src="${esc(doc.video_file)}" controls playsinline style="width:100%;max-height:50vh;background:#111"></video>`;
		if (doc.ad_text) {
			caption = `<p class="text-muted small" style="margin:.5rem 0 0;text-align:center">${esc(doc.ad_text)}</p>`;
		}
	} else if (doc.ad_type === "Image Carousel" && slides.length) {
		stage = `<img id="hs-ad-preview-image" src="${esc(slides[0])}" alt="" style="width:100%;max-height:50vh;object-fit:contain;background:#111" />`;
		caption = `<p style="margin:.5rem 0 0;text-align:center">${esc(doc.ad_text || "")}</p>`;
		if (slides.length > 1) {
			caption += `<p class="text-muted small" style="margin:.25rem 0 0;text-align:center">${slides.length} slides · each shows for 5 seconds</p>`;
		}
	} else if (doc.ad_text) {
		stage = `<div style="background:#111;color:#fff;padding:2rem;text-align:center">
			<div style="font-weight:600;margin-bottom:.5rem">${esc(doc.title || "")}</div>
			<div style="white-space:pre-line;opacity:.85">${esc(doc.ad_text)}</div>
		</div>`;
	} else {
		stage = `<div class="text-muted" style="padding:2rem;text-align:center">${__("Add ad text or media to preview this ad.")}</div>`;
	}

	const cta = doc.cta_url
		? `<a class="btn btn-primary btn-block" href="${esc(doc.cta_url)}" target="_blank" rel="noopener" style="margin-top:1rem">${esc(doc.cta_label || __("Learn more"))}</a>`
		: "";

	const dialog = new frappe.ui.Dialog({
		title: __("Ad preview"),
		size: "small",
		fields: [
			{
				fieldtype: "HTML",
				fieldname: "ad_preview",
				options: `<div style="max-width:26rem;margin:0 auto">${stage}${caption}${cta}</div>`,
			},
		],
		primary_action_label: __("Close"),
		primary_action() {
			clearInterval(dialog.hs_preview_timer);
			dialog.hide();
		},
	});

	dialog.show();

	if (doc.ad_type === "Image Carousel" && slides.length > 1) {
		let index = 0;
		dialog.hs_preview_timer = setInterval(() => {
			index = (index + 1) % slides.length;
			const img = dialog.$wrapper.find("#hs-ad-preview-image");
			if (img.length) img.attr("src", slides[index]);
		}, 5000);
	}

	dialog.$wrapper.on("hidden.bs.modal", () => clearInterval(dialog.hs_preview_timer));
}

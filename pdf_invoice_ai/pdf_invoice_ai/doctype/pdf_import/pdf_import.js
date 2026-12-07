frappe.ui.form.on("PDF Import", {
	refresh(frm) {
		if (frm.is_new()) return;

		if (!window.__pdf_import_realtime) {
			window.__pdf_import_realtime = true;
			frappe.realtime.on("pdf_import_update", (data) => {
				if (cur_frm && cur_frm.doctype === "PDF Import" && cur_frm.doc.name === data.name) {
					cur_frm.reload_doc();
				}
			});
		}

		const status = frm.doc.status;

		if (status === "Extracting") {
			frm.dashboard.set_headline(__("Reading the PDF with AI... this page updates automatically."));
			return;
		}

		if (["Pending", "Failed", "Extracted"].includes(status)) {
			frm.add_custom_button(status === "Pending" ? __("Extract Data") : __("Extract Again"), () => {
				const run = () =>
					frm.call("start_extraction").then(() => {
						frappe.show_alert({ message: __("Extraction started"), indicator: "blue" });
						frm.reload_doc();
					});
				frm.is_dirty() ? frm.save().then(run) : run();
			});
		}

		if (status === "Extracted") {
			frm.add_custom_button(
				__("Create Draft {0}", [frm.doc.target_doctype]),
				() => {
					const run = () =>
						frm.call("create_draft").then((r) => {
							if (r.message) frappe.set_route("Form", frm.doc.target_doctype, r.message);
						});
					frm.is_dirty() ? frm.save().then(run) : run();
				}
			).addClass("btn-primary");
			frm.dashboard.set_headline(
				__("Review the extracted data below. You can correct it before creating the draft.")
			);
		}

		if (frm.doc.created_document) {
			frm.add_custom_button(__("Open {0}", [frm.doc.target_doctype]), () =>
				frappe.set_route("Form", frm.doc.target_doctype, frm.doc.created_document)
			);
		}
	},
});
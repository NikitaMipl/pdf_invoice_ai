frappe.ui.form.on("PDF AI Settings", {
	refresh(frm) {
		["Anthropic", "OpenAI", "Gemini", "NVIDIA"].forEach((provider) => {
			frm.add_custom_button(
				provider,
				() => {
					const run = () =>
						frm.call("test_provider", { provider }).then((r) => {
							frappe.msgprint({
								title: __("Connection OK"),
								message: r.message,
								indicator: "green",
							});
						});
					frm.is_dirty() ? frm.save().then(run) : run();
				},
				__("Test Connection")
			);
		});
	},
});
frappe.listview_settings["PDF Import"] = {
	add_fields: ["status"],
	get_indicator(doc) {
		const colors = {
			Pending: "gray",
			Extracting: "blue",
			Extracted: "orange",
			Created: "green",
			Failed: "red",
		};
		return [__(doc.status), colors[doc.status] || "gray", "status,=," + doc.status];
	},
};
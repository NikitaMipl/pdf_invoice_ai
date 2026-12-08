frappe.pages["pdf-to-purchase-invoice"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("PDF to Purchase Invoice"),
		single_column: true,
	});

	page.body.html(`
		<div class="pdf-invoice-ai">
			<p class="text-muted">${__(
				"Upload a vendor invoice PDF. Review the extracted details and create an unsubmitted Purchase Invoice."
			)}</p>
			<div class="pdf-ai-upload">
				<input class="pdf-ai-file" type="file" accept="application/pdf,.pdf">
				<button class="btn btn-primary pdf-ai-extract">${__("Upload and Extract")}</button>
			</div>
			<p class="text-muted pdf-ai-privacy">${__(
				"The PDF is sent to Google Gemini for extraction. Verify every field, including taxes and totals, before submitting the invoice."
			)}</p>
			<div class="pdf-ai-review hide">
				<p class="pdf-ai-supplier-hint text-muted"></p>
				<div class="pdf-ai-links">
					<div class="pdf-ai-supplier"></div>
					<div class="pdf-ai-company"></div>
				</div>
				<div class="pdf-ai-fields">
					<div class="form-group">
						<label>${__("Supplier Invoice Number")}</label>
						<input class="form-control" data-field="supplier_invoice_number">
					</div>
					<div class="form-group">
						<label>${__("Invoice Date")}</label>
						<input class="form-control" type="date" data-field="invoice_date">
					</div>
					<div class="form-group">
						<label>${__("Due Date")}</label>
						<input class="form-control" type="date" data-field="due_date">
					</div>
					<div class="form-group">
						<label>${__("Currency")}</label>
						<input class="form-control" maxlength="3" data-field="currency">
					</div>
				</div>
				<div class="pdf-ai-items-heading">
					<h4>${__("Invoice Items")}</h4>
					<button class="btn btn-default btn-sm pdf-ai-add-item">${__("Add Item")}</button>
				</div>
				<div class="table-responsive">
					<table class="table table-bordered pdf-ai-items">
						<thead><tr>
							<th>${__("Item Code")}</th><th>${__("Description")}</th>
							<th>${__("Quantity")}</th><th>${__("Rate")}</th><th></th>
						</tr></thead>
						<tbody></tbody>
					</table>
				</div>
				<button class="btn btn-primary pdf-ai-create">${__("Create Draft Purchase Invoice")}</button>
			</div>
		</div>
	`);

	const $body = page.body;
	const supplierControl = frappe.ui.form.make_control({
		parent: $body.find(".pdf-ai-supplier"),
		df: { fieldtype: "Link", options: "Supplier", label: __("Supplier"), reqd: 1 },
		render_input: true,
	});
	supplierControl.refresh();
	const companyControl = frappe.ui.form.make_control({
		parent: $body.find(".pdf-ai-company"),
		df: { fieldtype: "Link", options: "Company", label: __("Company"), reqd: 1 },
		render_input: true,
	});
	companyControl.refresh();
	companyControl.set_value(frappe.defaults.get_default("Company"));

	let uploadedFileUrl;

	function addItemRow(item = {}) {
		const $row = $("<tr>");
		const fields = [
			["item_code", __("Existing Item Code"), "text"],
			["description", "", "text"],
			["qty", "1", "number"],
			["rate", "0", "number"],
		];

		fields.forEach(([name, placeholder, type]) => {
			const $input = $("<input>", {
				class: `form-control pdf-ai-item-${name}`,
				type,
				placeholder,
			});
			if (type === "number") {
				$input.attr({ min: name === "qty" ? "0.000001" : "0", step: "any" });
			}
			$input.val(item[name] == null ? "" : item[name]);
			$row.append($("<td>").append($input));
		});

		$row.append(
			$("<td>").append(
				$("<button>", {
					class: "btn btn-default btn-sm pdf-ai-remove-item",
					type: "button",
					text: __("Remove"),
				})
			)
		);
		$body.find(".pdf-ai-items tbody").append($row);
	}

	async function uploadAndExtract() {
		const file = $body.find(".pdf-ai-file")[0].files[0];
		if (!file) {
			frappe.msgprint(__("Choose a PDF file first."));
			return;
		}
		if (!file.name.toLowerCase().endsWith(".pdf") || file.size > 14 * 1024 * 1024) {
			frappe.msgprint(__("Choose a PDF file that is 14 MB or smaller."));
			return;
		}

		const formData = new FormData();
		formData.append("file", file);
		formData.append("is_private", "1");

		try {
			const response = await fetch("/api/method/upload_file", {
				method: "POST",
				headers: { "X-Frappe-CSRF-Token": frappe.csrf_token },
				body: formData,
			});
			const uploadResult = await response.json();
			if (!response.ok || !uploadResult.message || !uploadResult.message.file_url) {
				throw new Error(__("The PDF upload failed. Check your permissions and try again."));
			}

			uploadedFileUrl = uploadResult.message.file_url;
			const result = await frappe.call({
				method: "pdf_invoice_ai.api.extract_purchase_invoice",
				args: { file_url: uploadedFileUrl },
				freeze: true,
				freeze_message: __("Reading invoice PDF..."),
			});
			const invoice = result.message;
			$body.find(".pdf-ai-supplier-hint").text(
				invoice.supplier_name
					? __("Supplier detected: {0}. Select the matching Supplier below.", [
							invoice.supplier_name,
						])
					: __("Select the Supplier below.")
			);
			["supplier_invoice_number", "invoice_date", "due_date", "currency"].forEach((field) => {
				$body.find(`[data-field="${field}"]`).val(invoice[field] || "");
			});
			$body.find(".pdf-ai-items tbody").empty();
			(invoice.items || []).forEach((item) => addItemRow(item));
			if (!invoice.items || !invoice.items.length) {
				addItemRow();
			}
			$body.find(".pdf-ai-review").removeClass("hide");
		} catch (error) {
			frappe.msgprint({
				title: __("Could not read the PDF"),
				message: error.message || __("Check the PDF and Gemini configuration, then try again."),
			});
		}
	}

	async function createInvoice() {
		const items = [];
		$body.find(".pdf-ai-items tbody tr").each(function () {
			const $row = $(this);
			items.push({
				item_code: $row.find(".pdf-ai-item-item_code").val(),
				description: $row.find(".pdf-ai-item-description").val(),
				qty: $row.find(".pdf-ai-item-qty").val(),
				rate: $row.find(".pdf-ai-item-rate").val(),
			});
		});

		const invoiceData = {
			supplier_invoice_number: $body.find('[data-field="supplier_invoice_number"]').val(),
			invoice_date: $body.find('[data-field="invoice_date"]').val(),
			due_date: $body.find('[data-field="due_date"]').val(),
			currency: $body.find('[data-field="currency"]').val(),
			items,
		};

		try {
			const result = await frappe.call({
				method: "pdf_invoice_ai.api.create_purchase_invoice",
				args: {
					supplier: supplierControl.get_value(),
					company: companyControl.get_value(),
					invoice_data: JSON.stringify(invoiceData),
					file_url: uploadedFileUrl,
				},
				freeze: true,
				freeze_message: __("Creating draft Purchase Invoice..."),
			});
			frappe.set_route("Form", result.message.doctype, result.message.name);
		} catch (error) {
			frappe.msgprint({
				title: __("Could not create Purchase Invoice"),
				message: error.message || __("Check the supplier, company, item codes, and invoice values."),
			});
		}
	}

	$body.on("click", ".pdf-ai-extract", uploadAndExtract);
	$body.on("click", ".pdf-ai-add-item", () => addItemRow());
	$body.on("click", ".pdf-ai-remove-item", function () {
		$(this).closest("tr").remove();
	});
	$body.on("click", ".pdf-ai-create", createInvoice);
};

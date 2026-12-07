import base64
import json
import math
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

import frappe
import requests
from frappe import _
from frappe.utils import getdate, nowdate

MAX_PDF_SIZE = 14 * 1024 * 1024
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
MODEL_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")


def _check_invoice_permission():
	if frappe.session.user == "Guest":
		frappe.throw(_("Please sign in to use PDF Invoice AI."), frappe.PermissionError)
	if not frappe.db.exists("DocType", "Purchase Invoice"):
		frappe.throw(_("ERPNext must be installed to create Purchase Invoices."))
	frappe.has_permission("Purchase Invoice", "create", throw=True)


def _get_uploaded_pdf(file_url):
	if not isinstance(file_url, str) or not file_url:
		frappe.throw(_("Upload a PDF before continuing."))

	file_name = frappe.db.get_value(
		"File",
		{"file_url": file_url, "owner": frappe.session.user, "is_private": 1},
		"name",
	)
	if not file_name:
		frappe.throw(_("The uploaded PDF could not be found or is not accessible to you."))

	file_doc = frappe.get_doc("File", file_name)
	if not file_doc.file_name.lower().endswith(".pdf"):
		frappe.throw(_("Only PDF files are supported."))

	content = file_doc.get_content()
	if len(content) > MAX_PDF_SIZE:
		frappe.throw(_("PDF files must be 14 MB or smaller."))
	if not content.startswith(b"%PDF-"):
		frappe.throw(_("The uploaded file is not a valid PDF."))

	return file_doc, content


@frappe.whitelist()
def extract_purchase_invoice(file_url):
	"""Extract vendor invoice fields from an uploaded PDF using Gemini."""
	_check_invoice_permission()
	_, pdf_content = _get_uploaded_pdf(file_url)

	api_key = frappe.conf.get("gemini_api_key")
	if not isinstance(api_key, str) or not api_key:
		frappe.throw(
			_("Gemini is not configured. Add gemini_api_key to this site's site_config.json.")
		)

	model = frappe.conf.get("gemini_model") or "gemini-2.5-flash"
	if not isinstance(model, str) or not MODEL_PATTERN.fullmatch(model):
		frappe.throw(_("The configured Gemini model name is invalid."))

	prompt = """Extract the supplier's invoice details from this PDF.
Return only a JSON object with these keys:
supplier_name (string or null), supplier_invoice_number (string or null),
invoice_date (YYYY-MM-DD or null), due_date (YYYY-MM-DD or null),
currency (3-letter currency code or null), and items (array).
Each item must have item_code (string or null), description (string or null),
qty (number or null), and rate (number or null).
Use null for information that is absent or unreadable. Do not invent values.
Do not include tax as a line item unless it is explicitly an item on the invoice."""

	payload = {
		"contents": [
			{
				"parts": [
					{"text": prompt},
					{
						"inline_data": {
							"mime_type": "application/pdf",
							"data": base64.b64encode(pdf_content).decode("ascii"),
						}
					},
				]
			}
		],
		"generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
	}

	try:
		response = requests.post(
			GEMINI_URL.format(model=quote(model, safe="")),
			headers={"x-goog-api-key": api_key},
			json=payload,
			timeout=(10, 90),
		)
	except requests.RequestException:
		frappe.throw(_("Could not connect to Gemini. Check network access and try again."))

	if not response.ok:
		frappe.throw(
			_("Gemini returned HTTP {0}. Check the API key, model, and API quota.").format(
				response.status_code
			)
		)

	try:
		response_data = response.json()
		text = response_data["candidates"][0]["content"]["parts"][0]["text"]
		extracted = json.loads(text)
	except (ValueError, KeyError, IndexError, TypeError):
		frappe.throw(_("Gemini did not return valid invoice data. Try another PDF or model."))

	if (
		not isinstance(extracted, dict)
		or not isinstance(extracted.get("items"), list)
		or len(extracted["items"]) > 100
	):
		frappe.throw(_("Gemini returned invoice data in an unexpected format."))

	for field in ("supplier_name", "supplier_invoice_number", "invoice_date", "due_date", "currency"):
		if extracted.get(field) is not None and not isinstance(extracted[field], str):
			frappe.throw(_("Gemini returned invoice data in an unexpected format."))

	for item in extracted["items"]:
		if not isinstance(item, dict):
			frappe.throw(_("Gemini returned invoice data in an unexpected format."))
		for field in ("item_code", "description"):
			if item.get(field) is not None and not isinstance(item[field], str):
				frappe.throw(_("Gemini returned invoice data in an unexpected format."))
		for field in ("qty", "rate"):
			value = item.get(field)
			if value is not None:
				if (
					isinstance(value, bool)
					or not isinstance(value, int | float)
					or (isinstance(value, float) and not math.isfinite(value))
				):
					frappe.throw(_("Gemini returned invoice data in an unexpected format."))

	return extracted


def _parse_amount(value, label, allow_zero):
	try:
		amount = Decimal(str(value))
	except (InvalidOperation, TypeError, ValueError):
		frappe.throw(_("{0} must be a valid number.").format(label))

	if not amount.is_finite() or amount < 0 or (not allow_zero and amount == 0):
		frappe.throw(_("{0} must be a positive number.").format(label))
	amount_as_float = float(amount)
	if not math.isfinite(amount_as_float):
		frappe.throw(_("{0} is too large.").format(label))
	return amount_as_float


def _parse_date(value, label):
	if not value:
		return None
	try:
		return getdate(value)
	except (TypeError, ValueError):
		frappe.throw(_("{0} must be a valid date.").format(label))


@frappe.whitelist()
def create_purchase_invoice(supplier, company, invoice_data, file_url):
	"""Create an unsubmitted Purchase Invoice after the user reviews extracted values."""
	_check_invoice_permission()
	invoice_data = frappe.parse_json(invoice_data)
	if not isinstance(invoice_data, dict):
		frappe.throw(_("Invoice data must be an object."))

	supplier_doc = frappe.get_doc("Supplier", supplier)
	supplier_doc.check_permission("read")
	company_doc = frappe.get_doc("Company", company)
	company_doc.check_permission("read")
	file_doc, _ = _get_uploaded_pdf(file_url)

	items = invoice_data.get("items")
	if not isinstance(items, list) or not items or len(items) > 100:
		frappe.throw(_("Add between 1 and 100 invoice items."))

	invoice_date = _parse_date(invoice_data.get("invoice_date"), _("Invoice date"))
	due_date = _parse_date(invoice_data.get("due_date"), _("Due date"))
	currency = invoice_data.get("currency")
	if currency not in (None, ""):
		if not isinstance(currency, str) or not re.fullmatch(r"[A-Za-z]{3}", currency):
			frappe.throw(_("Currency must be a three-letter currency code."))
	if currency:
		currency = currency.upper()
	if currency and not frappe.db.exists("Currency", currency):
		frappe.throw(_("Currency {0} does not exist.").format(currency))
	supplier_invoice_number = invoice_data.get("supplier_invoice_number") or ""
	if not isinstance(supplier_invoice_number, str):
		frappe.throw(_("Supplier Invoice Number must be text."))

	doc = frappe.new_doc("Purchase Invoice")
	doc.supplier = supplier_doc.name
	doc.company = company_doc.name
	doc.posting_date = nowdate()
	doc.bill_date = invoice_date
	doc.due_date = due_date
	doc.bill_no = supplier_invoice_number.strip() or None
	if currency:
		doc.currency = currency

	for row in items:
		if not isinstance(row, dict):
			frappe.throw(_("Each invoice item must be an object."))

		item_code_value = row.get("item_code")
		if not isinstance(item_code_value, str):
			frappe.throw(_("Select an existing Item Code for every invoice line."))
		item_code = item_code_value.strip()
		if not item_code:
			frappe.throw(_("Select an existing Item Code for every invoice line."))
		item_doc = frappe.get_doc("Item", item_code)
		item_doc.check_permission("read")
		if item_doc.disabled:
			frappe.throw(_("Item {0} is disabled.").format(item_code))

		description_value = row.get("description")
		description = (
			description_value.strip()
			if isinstance(description_value, str)
			else item_doc.description or item_doc.item_name or ""
		)
		doc.append(
			"items",
			{
				"item_code": item_code,
				"description": description,
				"qty": _parse_amount(row.get("qty"), _("Quantity"), allow_zero=False),
				"rate": _parse_amount(row.get("rate"), _("Rate"), allow_zero=True),
			},
		)

	doc.insert()
	file_doc.attached_to_doctype = doc.doctype
	file_doc.attached_to_name = doc.name
	file_doc.save()
	return {"name": doc.name, "doctype": doc.doctype}

"""PDF -> Purchase Invoice / Purchase Receipt processing."""
import json

import frappe
from frappe import _
from frappe.utils import flt, getdate, nowdate

MAX_PDF_BYTES = 30 * 1024 * 1024


# --------------------------------------------------------------------------
# Step 1: extraction (background job)
# --------------------------------------------------------------------------
def _norm(value):
    return "".join(ch for ch in (value or "").lower() if ch.isalnum())


def _our_company_ids(settings):
    company = settings.get("company")
    if not company:
        return set(), set()
    info = frappe.db.get_value("Company", company, ["company_name", "tax_id"], as_dict=True) or {}
    names = {_norm(company), _norm(info.get("company_name"))} - {""}
    tax_ids = {_norm(info.get("tax_id"))} - {""}
    return names, tax_ids


def _is_our_company(name, tax_id, names, tax_ids):
    n, t = _norm(name), _norm(tax_id)
    if t and t in tax_ids:
        return True
    if n:
        for ours in names:
            if n == ours or (min(len(n), len(ours)) >= 6 and (n in ours or ours in n)):
                return True
    return False


def _fix_party_swap(data, settings):
    """If the AI picked OUR company as the supplier (the Bill To party), fix or flag it."""
    names, tax_ids = _our_company_ids(settings)
    if not (names or tax_ids):
        return ""
    if not _is_our_company(data.get("supplier_name"), data.get("supplier_tax_id"), names, tax_ids):
        return ""

    buyer_name, buyer_tax = data.get("buyer_name"), data.get("buyer_tax_id")
    buyer_is_us = _is_our_company(buyer_name, buyer_tax, names, tax_ids)
    if (buyer_name or buyer_tax) and not buyer_is_us:
        # the AI swapped the two parties: swap them back
        data["supplier_name"], data["buyer_name"] = buyer_name, data.get("supplier_name")
        data["supplier_tax_id"], data["buyer_tax_id"] = buyer_tax, data.get("supplier_tax_id")
        return _("Note: supplier and buyer were swapped by the AI and have been corrected. Please check the supplier.")

    data["supplier_name"] = None
    data["supplier_tax_id"] = None
    return _("Warning: the AI picked your own company (Bill To) as the supplier. "
             "Select the correct supplier in the Supplier (override) field.")

def _progress(import_name, message, user=None):
    """Show a live status line on the PDF Import form."""
    frappe.db.set_value("PDF Import", import_name, "error_message", message, update_modified=False)
    frappe.db.commit()
    frappe.publish_realtime("pdf_import_update", {"name": import_name}, user=user)


def run_extraction(import_name, user=None):
    """Reads the PDF, calls the chosen AI provider, stores the JSON."""
    try:
        from pdf_invoice_ai import ai_providers

        doc = frappe.get_doc("PDF Import", import_name)
        settings = frappe.get_single("PDF AI Settings")
        provider = doc.ai_provider or settings.default_provider or "Anthropic"

        _progress(import_name, "1/3 Worker picked up the job. Reading the PDF...", user)
        pdf_bytes = _get_pdf_bytes(doc.pdf_file)

        _progress(
            import_name,
            "2/3 PDF read ({0} KB). Sending to {1} and waiting for the reply...".format(
                len(pdf_bytes) // 1024, provider
            ),
            user,
        )
        data, model_used = ai_providers.extract(pdf_bytes, provider, doc.ai_model, settings)
        data = _normalize(data)
        party_note = _fix_party_swap(data, settings)

        _progress(import_name, "3/3 Reply received. Saving the extracted data...", user)
        doc.reload()
        doc.extracted_json = json.dumps(data, indent=2, ensure_ascii=False)
        doc.model_used = "{0} / {1}".format(provider, model_used)
        doc.status = "Extracted"
        doc.error_message = " ".join(filter(None, [party_note, _totals_warning(data)]))
        doc.save(ignore_permissions=True)
    except Exception as e:
        frappe.db.rollback()
        frappe.log_error(title="PDF Import extraction failed", message=frappe.get_traceback())
        frappe.db.set_value(
            "PDF Import", import_name, {"status": "Failed", "error_message": str(e)[:1000]}
        )
    finally:
        frappe.db.commit()
        frappe.publish_realtime("pdf_import_update", {"name": import_name}, user=user)


def _get_pdf_bytes(file_url):
    if not file_url:
        frappe.throw(_("Please attach a PDF file first."))
    file_doc = frappe.get_doc("File", {"file_url": file_url})
    content = file_doc.get_content()
    if isinstance(content, str):
        content = content.encode()
    if not content:
        frappe.throw(_("The attached file is empty."))
    if len(content) > MAX_PDF_BYTES:
        frappe.throw(_("The PDF is larger than 30 MB. Please attach a smaller file."))
    return content


def _normalize(data):
    data = data or {}
    items = []
    for line in data.get("items") or []:
        if not isinstance(line, dict):
            continue
        items.append(
            {
                "item_code": (line.get("item_code") or None),
                "description": (line.get("description") or None),
                "qty": flt(line.get("qty")),
                "uom": (line.get("uom") or None),
                "rate": flt(line.get("rate")),
                "amount": flt(line.get("amount")),
            }
        )
    data["items"] = items
    return data


def _totals_warning(data):
    subtotal = flt(data.get("subtotal"))
    line_sum = sum(flt(i.get("amount")) for i in data.get("items", []))
    if subtotal and abs(line_sum - subtotal) > max(1, subtotal * 0.02):
        return _("Warning: line amounts ({0}) do not match the subtotal ({1}). Please review the data.").format(
            line_sum, subtotal
        )
    if not data.get("items"):
        return _("Warning: no line items were found. Please review the data.")
    return ""


# --------------------------------------------------------------------------
# Step 2: create the draft document
# --------------------------------------------------------------------------
def create_document(import_doc):
    """Create a DRAFT Purchase Invoice / Purchase Receipt from the (reviewed) JSON."""
    try:
        data = json.loads(import_doc.extracted_json or "")
    except json.JSONDecodeError:
        frappe.throw(_("Extracted data is not valid JSON. Fix it or extract again."))
    data = _normalize(data)
    if not data["items"]:
        frappe.throw(_("There are no line items to create a document from."))

    settings = frappe.get_single("PDF AI Settings")
    target = import_doc.target_doctype
    company = (
        settings.company
        or frappe.defaults.get_user_default("Company")
        or frappe.db.get_single_value("Global Defaults", "default_company")
    )
    if not company:
        frappe.throw(_("Please set a Company in PDF AI Settings."))

    supplier = _find_supplier(data, settings, import_doc.supplier)
    bill_no = (data.get("invoice_number") or "").strip()
    _check_duplicate(target, supplier, bill_no)

    posting_date = _date(data.get("invoice_date")) or getdate(nowdate())

    doc = frappe.new_doc(target)
    doc.company = company
    doc.supplier = supplier
    doc.set_posting_time = 1
    doc.posting_date = posting_date

    if target == "Purchase Invoice":
        doc.bill_no = bill_no or None
        doc.bill_date = posting_date
        due = _date(data.get("due_date"))
        if due and due >= posting_date:
            doc.due_date = due
    else:
        doc.supplier_delivery_note = bill_no or None

    _set_currency(doc, data.get("currency"), company, posting_date)

    for row in _build_items(data, supplier, settings, target):
        doc.append("items", row)

    if settings.purchase_taxes_template:
        doc.taxes_and_charges = settings.purchase_taxes_template
        _call_if_exists(doc, "set_taxes")

    _call_if_exists(doc, "set_missing_values")
    doc.insert()  # stays Draft - a person reviews and submits

    _attach_pdf(import_doc.pdf_file, target, doc.name)
    return doc.name


def _find_supplier(data, settings, override=None):
    if override:
        return override

    tax_id = (data.get("supplier_tax_id") or "").strip()
    name = (data.get("supplier_name") or "").strip()

    if tax_id:
        found = frappe.db.get_value("Supplier", {"tax_id": tax_id, "disabled": 0})
        if found:
            return found
    if name:
        found = frappe.db.get_value("Supplier", {"supplier_name": name, "disabled": 0})
        if found:
            return found
        matches = frappe.get_all(
            "Supplier",
            filters={"supplier_name": ["like", f"%{name}%"], "disabled": 0},
            pluck="name",
            limit=2,
        )
        if len(matches) == 1:
            return matches[0]

    if settings.create_supplier_if_missing and name:
        return _create_supplier(name, tax_id)
    if settings.default_supplier:
        return settings.default_supplier

    frappe.throw(
        _("No matching Supplier found for '{0}'. Select one in the Supplier (override) field, "
          "or set a Default Supplier in PDF AI Settings.").format(name or _("(not found on PDF)"))
    )


def _create_supplier(name, tax_id):
    group = frappe.db.get_single_value("Buying Settings", "supplier_group") or "All Supplier Groups"
    supplier = frappe.get_doc(
        {
            "doctype": "Supplier",
            "supplier_name": name,
            "supplier_group": group,
            "supplier_type": "Company",
            "tax_id": tax_id or None,
        }
    )
    supplier.insert()
    return supplier.name


def _find_item(line, supplier):
    code = (line.get("item_code") or "").strip()
    desc = (line.get("description") or "").strip()

    if code:
        if frappe.db.exists("Item", {"name": code, "disabled": 0}):
            return code
        parent = frappe.db.get_value(
            "Item Supplier", {"supplier": supplier, "supplier_part_no": code, "parenttype": "Item"}, "parent"
        )
        if parent:
            return parent
    if desc:
        found = frappe.db.get_value("Item", {"item_name": desc, "disabled": 0})
        if found:
            return found
        matches = frappe.get_all(
            "Item",
            filters={"item_name": ["like", f"%{desc[:60]}%"], "disabled": 0},
            pluck="name",
            limit=2,
        )
        if len(matches) == 1:
            return matches[0]
    return None


def _build_items(data, supplier, settings, target):
    rows = []
    for line in data["items"]:
        desc = (line.get("description") or "").strip()
        item = _find_item(line, supplier)
        if not item:
            if not settings.default_item:
                frappe.throw(
                    _("No matching Item for '{0}' and no Default Item is set in PDF AI Settings.").format(desc)
                )
            item = settings.default_item

        qty = flt(line.get("qty")) or 1
        rate = flt(line.get("rate"))
        if not rate and flt(line.get("amount")):
            rate = flt(line.get("amount")) / qty

        row = {"item_code": item, "qty": qty, "rate": rate}
        if desc:
            row["description"] = desc
        if settings.default_warehouse:
            row["warehouse"] = settings.default_warehouse
        elif target == "Purchase Receipt":
            frappe.throw(_("Please set a Default Warehouse in PDF AI Settings (needed for Purchase Receipts)."))
        rows.append(row)
    return rows


def _check_duplicate(target, supplier, bill_no):
    if not bill_no:
        return
    field = "bill_no" if target == "Purchase Invoice" else "supplier_delivery_note"
    existing = frappe.db.get_value(target, {"supplier": supplier, field: bill_no, "docstatus": ["!=", 2]})
    if existing:
        frappe.throw(_("{0} {1} already exists for this supplier and bill number {2}.").format(target, existing, bill_no))


def _set_currency(doc, currency, company, posting_date):
    if not currency or not frappe.db.exists("Currency", currency):
        return
    doc.currency = currency
    try:
        company_currency = frappe.get_cached_value("Company", company, "default_currency")
        if currency != company_currency:
            from erpnext.setup.utils import get_exchange_rate

            doc.conversion_rate = get_exchange_rate(currency, company_currency, posting_date) or 1
    except Exception:
        pass


def _call_if_exists(doc, method):
    if hasattr(doc, method):
        getattr(doc, method)()


def _date(value):
    try:
        return getdate(value) if value else None
    except Exception:
        return None


def _attach_pdf(file_url, doctype, name):
    if not file_url:
        return
    try:
        src = frappe.get_doc("File", {"file_url": file_url})
        frappe.get_doc(
            {
                "doctype": "File",
                "file_url": file_url,
                "file_name": src.file_name,
                "is_private": src.is_private,
                "attached_to_doctype": doctype,
                "attached_to_name": name,
            }
        ).insert(ignore_permissions=True)
    except Exception:
        frappe.log_error(title="PDF Import: could not attach PDF", message=frappe.get_traceback())
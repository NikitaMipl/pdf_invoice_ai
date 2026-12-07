def run_extraction(import_name, user=None):
    """Background job. Reads the PDF, calls the chosen AI provider, stores the JSON."""
    from pdf_invoice_ai import ai_providers

    doc = frappe.get_doc("PDF Import", import_name)
    try:
        settings = frappe.get_single("PDF AI Settings")
        provider = doc.ai_provider or settings.default_provider or "Anthropic"
        pdf_bytes = _get_pdf_bytes(doc.pdf_file)
        data, model_used = ai_providers.extract(pdf_bytes, provider, doc.ai_model, settings)
        data = _normalize(data)

        doc.extracted_json = json.dumps(data, indent=2, ensure_ascii=False)
        doc.model_used = "{0} / {1}".format(provider, model_used)
        doc.status = "Extracted"
        doc.error_message = _totals_warning(data) or ""
        doc.save(ignore_permissions=True)
    except Exception as e:
        frappe.db.rollback()
        frappe.log_error(title="PDF Import extraction failed", message=frappe.get_traceback())
        doc.reload()
        doc.db_set({"status": "Failed", "error_message": str(e)[:1000]})
    finally:
        frappe.db.commit()
        frappe.publish_realtime("pdf_import_update", {"name": import_name}, user=user)
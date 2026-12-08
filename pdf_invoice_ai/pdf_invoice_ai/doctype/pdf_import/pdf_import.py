import frappe
from frappe import _
from frappe.model.document import Document


class PDFImport(Document):
    def validate(self):
        if self.pdf_file and not self.pdf_file.lower().endswith(".pdf"):
            frappe.throw(_("Please attach a PDF file."))

    @frappe.whitelist()
    def start_extraction(self):
        self.check_permission("write")
        if not self.pdf_file:
            frappe.throw(_("Please attach a PDF file first."))
        self.db_set({"status": "Extracting", "error_message": ""})
        frappe.enqueue(
            "pdf_invoice_ai.processing.run_extraction",
            queue="long",
            timeout=900,
            import_name=self.name,
            user=frappe.session.user,
            enqueue_after_commit=True,
        )

    @frappe.whitelist()
    def reset_status(self):
        self.check_permission("write")
        self.db_set({"status": "Pending", "error_message": ""})

    @frappe.whitelist()
    def create_draft(self):
        self.check_permission("write")
        if self.created_document:
            frappe.throw(_("A document was already created from this import."))
        from pdf_invoice_ai.processing import create_document

        name = create_document(self)
        self.db_set({"created_document": name, "status": "Created", "error_message": ""})
        return name
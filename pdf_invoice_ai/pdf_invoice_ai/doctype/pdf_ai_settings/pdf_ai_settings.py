import frappe
from frappe.model.document import Document


class PDFAISettings(Document):
    @frappe.whitelist()
    def test_provider(self, provider):
        frappe.only_for("System Manager")
        from pdf_invoice_ai import ai_providers

        return ai_providers.test(provider, self)
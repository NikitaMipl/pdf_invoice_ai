"""Talks to the AI providers (Anthropic, OpenAI, Google Gemini) over plain HTTPS.

Only `requests` is needed, which Frappe already includes.
"""
import base64
import json

import frappe
import requests
from frappe import _

TIMEOUT = 300
GEMINI_MAX_PDF_BYTES = 18 * 1024 * 1024

PROVIDERS = {
    "Anthropic": {"key": "anthropic_api_key", "model": "anthropic_model", "default_model": "claude-sonnet-4-6"},
    "OpenAI": {"key": "openai_api_key", "model": "openai_model", "default_model": "gpt-4o"},
    "Gemini": {"key": "gemini_api_key", "model": "gemini_model", "default_model": "gemini-2.5-flash"},
}

EXTRACTION_PROMPT = """You are an accounts-payable data extraction assistant.
Read the attached supplier document (invoice, bill, receipt or delivery note) and
return ONE JSON object and nothing else (no markdown fences, no commentary).
Use null for anything that is not present on the document.

{
  "document_type": "invoice | receipt | delivery_note | other",
  "supplier_name": "name of the SELLER who issued the document",
  "supplier_tax_id": "seller's tax number (GSTIN / VAT / TIN) or null",
  "invoice_number": "supplier's invoice / bill number",
  "invoice_date": "YYYY-MM-DD",
  "due_date": "YYYY-MM-DD or null",
  "currency": "ISO code such as INR, USD, EUR",
  "items": [
    {
      "item_code": "supplier's part/SKU code or null",
      "description": "line description",
      "qty": 0,
      "uom": "unit such as Nos, Kg, Box or null",
      "rate": 0,
      "amount": 0
    }
  ],
  "subtotal": 0,
  "tax_total": 0,
  "grand_total": 0
}

Rules:
- rate is the unit price BEFORE tax. amount = qty x rate before tax.
- Numbers must be plain numbers (no currency symbols or thousands separators).
- The supplier is the seller, never the buyer / bill-to company.
- One entry in items per line item. Do not invent lines or values.
"""


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------
def extract(pdf_bytes, provider, model_override, settings):
    """Returns (data_dict, model_name_used)."""
    api_key, model = _credentials(provider, model_override, settings)
    text = _call(provider, api_key, model, EXTRACTION_PROMPT, pdf_bytes, json_mode=True)
    return _parse_json(text), model


def test(provider, settings):
    """Tiny text-only request to check that the key and model work."""
    api_key, model = _credentials(provider, None, settings)
    text = _call(provider, api_key, model, "Reply with the single word OK.", None, json_mode=False)
    return "{0} / {1}: {2}".format(provider, model, (text or "").strip()[:100])


# --------------------------------------------------------------------------
# Internals
# --------------------------------------------------------------------------
def _credentials(provider, model_override, settings):
    cfg = PROVIDERS.get(provider)
    if not cfg:
        frappe.throw(_("Unknown AI provider: {0}").format(provider))
    api_key = settings.get_password(cfg["key"], raise_exception=False)
    if not api_key:
        frappe.throw(_("Please enter the {0} API key in PDF AI Settings.").format(provider))
    model = (model_override or "").strip() or settings.get(cfg["model"]) or cfg["default_model"]
    return api_key, model


def _call(provider, api_key, model, prompt, pdf_bytes, json_mode):
    b64 = base64.standard_b64encode(pdf_bytes).decode() if pdf_bytes else None
    if provider == "Anthropic":
        return _anthropic(api_key, model, prompt, b64)
    if provider == "OpenAI":
        return _openai(api_key, model, prompt, b64, json_mode)
    if provider == "Gemini":
        if pdf_bytes and len(pdf_bytes) > GEMINI_MAX_PDF_BYTES:
            frappe.throw(_("This PDF is too large for Gemini (limit about 18 MB). Use another provider."))
        return _gemini(api_key, model, prompt, b64, json_mode)
    frappe.throw(_("Unknown AI provider: {0}").format(provider))


def _anthropic(api_key, model, prompt, b64):
    content = []
    if b64:
        content.append(
            {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": b64}}
        )
    content.append({"type": "text", "text": prompt})

    data = _post(
        "https://api.anthropic.com/v1/messages",
        {"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
        {"model": model, "max_tokens": 4000, "messages": [{"role": "user", "content": content}]},
    )
    return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


def _openai(api_key, model, prompt, b64, json_mode):
    content = []
    if b64:
        content.append(
            {
                "type": "input_file",
                "filename": "document.pdf",
                "file_data": "data:application/pdf;base64," + b64,
            }
        )
    content.append({"type": "input_text", "text": prompt})

    payload = {"model": model, "input": [{"role": "user", "content": content}], "max_output_tokens": 4000}
    if json_mode:
        payload["text"] = {"format": {"type": "json_object"}}

    data = _post(
        "https://api.openai.com/v1/responses",
        {"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
        payload,
    )
    text = ""
    for item in data.get("output", []):
        if item.get("type") == "message":
            for part in item.get("content", []):
                if part.get("type") == "output_text":
                    text += part.get("text", "")
    return text


def _gemini(api_key, model, prompt, b64, json_mode):
    parts = []
    if b64:
        parts.append({"inline_data": {"mime_type": "application/pdf", "data": b64}})
    parts.append({"text": prompt})

    payload = {"contents": [{"parts": parts}]}
    if json_mode:
        payload["generationConfig"] = {"responseMimeType": "application/json"}

    data = _post(
        "https://generativelanguage.googleapis.com/v1beta/models/{0}:generateContent".format(model),
        {"x-goog-api-key": api_key, "Content-Type": "application/json"},
        payload,
    )
    candidates = data.get("candidates") or []
    if not candidates:
        frappe.throw(_("Gemini returned no answer (the request may have been blocked)."))
    parts = (candidates[0].get("content") or {}).get("parts") or []
    return "".join(p.get("text", "") for p in parts)


def _post(url, headers, payload):
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=TIMEOUT)
    except requests.RequestException as e:
        frappe.throw(_("Could not reach the AI service: {0}").format(str(e)[:200]))
    if response.status_code >= 400:
        frappe.throw(_("AI service error ({0}): {1}").format(response.status_code, _error_text(response)))
    return response.json()


def _error_text(response):
    try:
        err = response.json().get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err)[:300]
        return str(err or response.text)[:300]
    except Exception:
        return response.text[:300]


def _parse_json(text):
    text = text or ""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        frappe.throw(_("The AI response did not contain JSON."))
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        frappe.throw(_("The AI response was not valid JSON. Please try extracting again."))
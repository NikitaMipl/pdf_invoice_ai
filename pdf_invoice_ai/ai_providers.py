"""Talks to the AI providers (Anthropic, OpenAI, Google Gemini, NVIDIA, Groq, OpenRouter) over plain HTTPS.

Only `requests` is needed, which Frappe already includes.
NVIDIA scanned-PDF support additionally needs the optional `pymupdf` package.
"""
import base64
import io
import json
import time
import re

import frappe
import requests
from frappe import _

TIMEOUT = 120
GEMINI_MAX_PDF_BYTES = 18 * 1024 * 1024

NVIDIA_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
NVIDIA_DEFAULT_VISION_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
NVIDIA_MAX_PAGES = 3
NVIDIA_IMAGE_MAX_BYTES = 170 * 1024
NVIDIA_MAX_TEXT_CHARS = 60000
MIN_TEXT_CHARS = 80

# Groq and OpenRouter: OpenAI-style chat APIs with free tiers. No PDF input, so we send the PDF text.
CHAT_URLS = {
    "Groq": "https://api.groq.com/openai/v1/chat/completions",
    "OpenRouter": "https://openrouter.ai/api/v1/chat/completions",
}
CHAT_MAX_TEXT_CHARS = 24000
# Vision models used for scanned PDFs (override with a groq_vision_model / openrouter_vision_model setting)
CHAT_VISION_MODELS = {"Groq": "qwen/qwen3.8-27b", "OpenRouter": "openrouter/free"}

PROVIDERS = {
    "Anthropic": {"key": "anthropic_api_key", "model": "anthropic_model", "default_model": "claude-sonnet-4-6"},
    "OpenAI": {"key": "openai_api_key", "model": "openai_model", "default_model": "gpt-4o"},
    "Gemini": {"key": "gemini_api_key", "model": "gemini_model", "default_model": "gemini-2.5-flash"},
    "NVIDIA": {"key": "nvidia_api_key", "model": "nvidia_model", "default_model": "nvidia/nemotron-3.5-super-vl-120b-a12b"},
    "Groq": {"key": "groq_api_key", "model": "groq_model", "default_model": "openai/gpt-oss-120b"},
    "OpenRouter": {
        "key": "openrouter_api_key",
        "model": "openrouter_model",
        "default_model": "meta/muse-ember-1.1:free",
    },
}

EXTRACTION_PROMPT = """You are an accounts-payable data extraction assistant.
Read the attached supplier document (invoice, bill, receipt or delivery note) and
return ONE JSON object and nothing else (no markdown fences, no commentary).
Use null for anything that is not present on the document.

{
  "document_type": "invoice | receipt | delivery_note | other",
  "supplier_name": "the SELLER who ISSUED this document (see the rules below)",
  "supplier_tax_id": "the seller's tax number (GSTIN / VAT / TIN) or null",
  "buyer_name": "the party the document is billed TO (Bill To / Buyer / Customer)",
  "buyer_tax_id": "the buyer's tax number or null",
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

WHO IS THE SUPPLIER (very important):
- This is a bill RECEIVED from a supplier. The supplier is the party that ISSUED it and
  is owed the money. Usually this is the company in the letterhead or logo at the top, or
  the "From", "Sold by", "Seller", "Vendor" or "Supplier" party, or the party whose bank
  account details are shown for payment.
- The party under "Bill To", "Billed To", "Invoice To", "Ship To", "Consignee", "Buyer",
  "Customer" or "Sold To" is the BUYER. It is never the supplier. Put that party only in
  buyer_name and buyer_tax_id. Never copy Bill To / Ship To details into supplier_name or
  supplier_tax_id.

Other rules:
- rate is the unit price BEFORE tax. amount = qty x rate before tax.
- Numbers must be plain numbers (no currency symbols or thousands separators).
- One entry in items per line item. Do not invent lines or values.
"""

def _build_prompt(settings):
    """Adds our own company's details so the model knows which party is the buyer."""
    prompt = EXTRACTION_PROMPT
    company = (settings.get("company") or "").strip()
    if company:
        info = frappe.db.get_value("Company", company, ["company_name", "tax_id"], as_dict=True) or {}
        prompt += "\nOUR company, the BUYER who received this bill, is: {0}".format(
            info.get("company_name") or company
        )
        if info.get("tax_id"):
            prompt += " (tax id {0})".format(info["tax_id"])
        prompt += (
            ".\nThe supplier is the OTHER party. If a party on the document matches our company, "
            "it is the buyer, not the supplier.\n"
        )
    return prompt


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------
def extract(pdf_bytes, provider, model_override, settings):
    """Returns (data_dict, model_label_used)."""
    api_key, model = _credentials(provider, model_override, settings)
    prompt = _build_prompt(settings)

    if provider == "NVIDIA":
        return _nvidia_extract(pdf_bytes, api_key, model, settings, prompt)
    if provider in CHAT_URLS:
        return _chat_extract(provider, pdf_bytes, api_key, model, prompt, settings)

    text = _call(provider, api_key, model, prompt, pdf_bytes, json_mode=True)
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
    if provider == "NVIDIA":
        return _nvidia_chat(api_key, model, prompt)
    if provider in CHAT_URLS:
        return _chat(CHAT_URLS[provider], api_key, model, prompt)[0]
    frappe.throw(_("Unknown AI provider: {0}").format(provider))


# ---- Anthropic -----------------------------------------------------------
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


# ---- OpenAI --------------------------------------------------------------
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


# ---- Gemini --------------------------------------------------------------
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


# ---- NVIDIA (OpenAI-compatible chat completions, no native PDF input) ----
def _nvidia_extract(pdf_bytes, api_key, text_model, settings, prompt):
    text = _pdf_text(pdf_bytes)

    # 1) PDF with selectable text -> text model
    if len(text.strip()) >= MIN_TEXT_CHARS:
        full_prompt = prompt + '\n\nDocument text:\n"""\n' + text[:NVIDIA_MAX_TEXT_CHARS] + '\n"""'
        out = _nvidia_chat(api_key, text_model, full_prompt)
        return _parse_json(out), "{0} (text)".format(text_model)

    # 2) Scanned PDF -> vision model with page images
    vision_model = settings.get("nvidia_vision_model") or NVIDIA_DEFAULT_VISION_MODEL
    images = _pdf_page_images(pdf_bytes)
    content = [{"type": "text", "text": prompt}]
    for img_b64 in images:
        content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + img_b64}})
    out = _nvidia_chat(api_key, vision_model, content)
    return _parse_json(out), "{0} (scanned pages)".format(vision_model)

def _nvidia_chat(api_key, model, content):
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "max_tokens": 8000,
        "temperature": 0,
        "stream": False,
    }
    if "nemotron" in model.lower():
        # ask reasoning-capable Nemotron models to answer directly instead of "thinking" first
        payload["chat_template_kwargs"] = {"enable_thinking": False}

    data = _post(
        NVIDIA_URL,
        {
            "Authorization": "Bearer " + api_key,
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        payload,
    )
    choices = data.get("choices") or []
    if not choices:
        frappe.throw(_("NVIDIA returned no answer."))
    choice = choices[0]
    message = choice.get("message") or {}
    text = message.get("content") or ""
    if not text.strip():
        reason = choice.get("finish_reason")
        frappe.logger("pdf_invoice_ai").error(
            "NVIDIA empty content (finish_reason=%s): %s", reason, str(message)[:500]
        )
        frappe.throw(
            _("NVIDIA returned an empty answer (finish reason: {0}). Try a different text model.").format(reason)
        )
    return text
    data = _post(
        NVIDIA_URL,
        {
            "Authorization": "Bearer " + api_key,
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": 8000,
            "temperature": 0,
            "stream": False,
        },
    )
    choices = data.get("choices") or []
    if not choices:
        frappe.throw(_("NVIDIA returned no answer."))
    return (choices[0].get("message") or {}).get("content") or ""


# ---- Groq / OpenRouter (OpenAI-style chat completions, text only) -------
def _chat_extract(provider, pdf_bytes, api_key, model, prompt, settings):
    text = _pdf_text(pdf_bytes)

    # 1) PDF with selectable text -> text model
    if len(text.strip()) >= MIN_TEXT_CHARS:
        if len(text) > CHAT_MAX_TEXT_CHARS:
            frappe.throw(
                _("This PDF has too much text for the free {0} limits. Use a shorter PDF or another provider.").format(
                    provider
                )
            )
        full_prompt = prompt + '\n\nDocument text:\n"""\n' + text + '\n"""'
        out, used = _chat(CHAT_URLS[provider], api_key, model, full_prompt)
        return _parse_json(out), f"{used} (text)"

    # 2) Scanned PDF -> vision model with page images
    vision_model = settings.get(provider.lower() + "_vision_model") or CHAT_VISION_MODELS[provider]
    content = [{"type": "text", "text": prompt}]
    for img_b64 in _pdf_page_images(pdf_bytes):
        content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + img_b64}})
    out, used = _chat(CHAT_URLS[provider], api_key, vision_model, content)
    return _parse_json(out), f"{used} (scanned pages)"


def _chat(url, api_key, model, content):
    """Returns (answer_text, model_that_answered). OpenRouter may pick the model, so we report it."""
    data = _post(
        url,
        {"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
        {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": 8000 if "openrouter" in url else 4000,
            "temperature": 0,
        },
        retries=2,
    )
    choices = data.get("choices") or []
    if not choices:
        frappe.throw(_("The AI service returned no answer."))
    choice = choices[0]
    text = (choice.get("message") or {}).get("content") or ""
    if choice.get("finish_reason") == "length":
        frappe.throw(_("The AI answer was cut off before it finished. Try a shorter PDF or another model."))
    if not text.strip():
        frappe.throw(_("The AI service returned an empty answer. Try a different model."))
    return text, data.get("model") or model


def _pdf_text(pdf_bytes):
    try:
        from pypdf import PdfReader
    except ImportError:
        try:
            from PyPDF2 import PdfReader
        except ImportError:
            return ""
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        return "\n\n".join((page.extract_text() or "") for page in reader.pages)
    except Exception:
        return ""


def _pdf_page_images(pdf_bytes):
    try:
        import fitz  # PyMuPDF
    except ImportError:
        frappe.throw(
            _("This PDF has no selectable text (it looks scanned). NVIDIA needs the optional 'pymupdf' "
              "package to read scanned PDFs. Install it, or use Anthropic / OpenAI / Gemini for this file.")
        )

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    images = []
    try:
        for index in range(min(len(doc), NVIDIA_MAX_PAGES)):
            page = doc[index]
            data = b""
            # shrink until the JPEG fits NVIDIA's inline-image size limit
            for zoom, quality in ((1.5, 70), (1.2, 60), (1.0, 50), (0.8, 40)):
                pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
                data = pix.tobytes("jpeg", jpg_quality=quality)
                if len(data) <= NVIDIA_IMAGE_MAX_BYTES:
                    break
            images.append(base64.standard_b64encode(data).decode())
    finally:
        doc.close()
    return images


# ---- shared helpers ------------------------------------------------------
def _post(url, headers, payload, retries=0):
    logger = frappe.logger("pdf_invoice_ai")
    host = url.split("/")[2]
    started = time.time()
    logger.info("Sending request to %s (model=%s)", host, payload.get("model"))
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=TIMEOUT)
    except requests.RequestException as e:
        logger.error("Request to %s failed after %.1fs: %s", host, time.time() - started, str(e)[:200])
        frappe.throw(_("Could not reach the AI service: {0}").format(str(e)[:200]))
    logger.info("Reply from %s: HTTP %s after %.1fs", host, response.status_code, time.time() - started)
    while response.status_code == 429 and retries > 0:
        retries -= 1
        wait = min(_retry_after(response), 30)
        logger.info("Rate limited by %s, retrying in %ss", host, wait)
        time.sleep(wait)
        try:
            response = requests.post(url, headers=headers, json=payload, timeout=TIMEOUT)
        except requests.RequestException as e:
            frappe.throw(_("Could not reach the AI service: {0}").format(str(e)[:200]))
    if response.status_code >= 400:
        frappe.throw(_("AI service error ({0}): {1}").format(response.status_code, _error_text(response)))
    return response.json()


def _retry_after(response):
    try:
        return max(1, int(float(response.headers.get("retry-after", 15))))
    except ValueError:
        return 15


def _error_text(response):
    try:
        body = response.json()
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict):
            return str(err.get("message") or err)[:300]
        return str(err or body.get("detail") or response.text)[:300]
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

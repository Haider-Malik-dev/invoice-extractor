"""Load a document, ask Claude for the invoice fields, then normalise and validate."""

import base64
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from invoicex.errors import FileTooLargeError, InputError, LLMError, UnsupportedFileError
from invoicex.llm import LLMSettings, create_client, request_json
from invoicex.normalize import normalize_invoice
from invoicex.schema import INVOICE_JSON_SCHEMA, ExtractionResult, RawInvoice
from invoicex.validate import validate_invoice

# The API caps a request at 32 MB, and base64 makes the file a third bigger.
# 22 MB of raw file encodes to ~29 MB, which leaves room for the prompt and JSON.
MAX_FILE_BYTES = 22 * 1024 * 1024

SUPPORTED_SUFFIXES = frozenset({".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp"})

SYSTEM_PROMPT = """\
You extract data from invoices for an accounts-payable system.

- Copy values from the document. Do not calculate a value that is not printed; use null.
- Dates: convert to YYYY-MM-DD. Use the vendor's country to decide whether a date like \
04/03/2026 is day-first or month-first.
- Amounts and quantities: plain decimals with '.' as the decimal separator, no thousands \
separators, no currency symbols. 1.234,56 becomes 1234.56.
- Discounts and credits are negative amounts.
- Currency: the ISO 4217 code. If none is printed, infer it from the symbol and the \
vendor's country.
- line_items: one entry per billed row, including discount rows. Subtotal, tax and total \
rows are not line items.
- If the document is not an invoice, return null for every field and no line items."""

USER_PROMPT = "Extract the invoice fields from this document."


def detect_media_type(data: bytes) -> str | None:
    """Identify the file from its magic bytes; file names and upload headers lie."""
    if b"%PDF-" in data[:1024]:
        return "application/pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def build_content(data: bytes, media_type: str) -> list[dict[str, Any]]:
    block_type = "document" if media_type == "application/pdf" else "image"
    source = {
        "type": "base64",
        "media_type": media_type,
        "data": base64.standard_b64encode(data).decode("ascii"),
    }
    # The document goes before the instruction, as the API docs recommend.
    return [{"type": block_type, "source": source}, {"type": "text", "text": USER_PROMPT}]


def _too_large(source: str, size: int) -> FileTooLargeError:
    return FileTooLargeError(
        f"{source} is {size / 2**20:.1f} MB; the limit is {MAX_FILE_BYTES // 2**20} MB "
        "because the API caps requests at 32 MB after base64 encoding"
    )


class InvoiceExtractor:
    def __init__(self, client: Any = None, settings: LLMSettings | None = None) -> None:
        self.settings = settings or LLMSettings.from_env()
        self._client = client

    @property
    def client(self) -> Any:
        # Created on first use so the API can start (and answer /health) without a key.
        if self._client is None:
            self._client = create_client()
        return self._client

    def extract(self, data: bytes, source: str) -> ExtractionResult:
        if len(data) > MAX_FILE_BYTES:
            raise _too_large(source, len(data))
        media_type = detect_media_type(data)
        if media_type is None:
            raise UnsupportedFileError(
                f"{source}: unsupported file type; expected PDF, PNG, JPEG, GIF or WebP"
            )

        response = request_json(
            self.client,
            self.settings,
            system=SYSTEM_PROMPT,
            content=build_content(data, media_type),
            schema=INVOICE_JSON_SCHEMA,
        )
        try:
            raw = RawInvoice.model_validate(response.data)
        except ValidationError as exc:
            raise LLMError(
                f"model output did not match the invoice schema ({exc.error_count()} errors)"
            ) from exc

        invoice, warnings = normalize_invoice(raw)
        warnings += validate_invoice(invoice)
        return ExtractionResult(
            source=source,
            model=response.model,
            invoice=invoice,
            warnings=warnings,
            needs_review=bool(warnings),
        )

    def extract_file(self, path: Path) -> ExtractionResult:
        try:
            size = path.stat().st_size
            if size > MAX_FILE_BYTES:
                raise _too_large(str(path), size)
            data = path.read_bytes()
        except OSError as exc:
            raise InputError(f"could not read {path}: {exc.strerror}") from exc
        return self.extract(data, str(path))

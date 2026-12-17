"""Business-rule checks on a normalised invoice.

Nothing here raises. Each failed rule becomes a human-readable warning, and any
warning marks the invoice for review. A wrong total is exactly the kind of thing a
person should look at, but it shouldn't throw away the rest of the extraction.
"""

from decimal import Decimal

from invoicex.normalize import ISO_4217_CODES
from invoicex.schema import Invoice

# Two cents absorbs per-line rounding on typical invoices without hiding real errors.
DEFAULT_TOLERANCE = Decimal("0.02")

REQUIRED_FIELDS = ("vendor_name", "invoice_number", "invoice_date", "total")


def _close(a: Decimal, b: Decimal, tolerance: Decimal) -> bool:
    return abs(a - b) <= tolerance


def validate_invoice(invoice: Invoice, tolerance: Decimal = DEFAULT_TOLERANCE) -> list[str]:
    warnings = [f"missing {name}" for name in REQUIRED_FIELDS if getattr(invoice, name) is None]

    if invoice.currency is None:
        warnings.append("missing currency")
    elif invoice.currency not in ISO_4217_CODES:
        warnings.append(f"unknown currency code {invoice.currency!r}")

    if not invoice.line_items:
        warnings.append("no line items")

    for n, item in enumerate(invoice.line_items, start=1):
        if item.quantity is None or item.unit_price is None or item.amount is None:
            continue
        expected = item.quantity * item.unit_price
        if not _close(expected, item.amount, tolerance):
            warnings.append(
                f"line {n}: quantity x unit_price = {expected:.2f} but amount is {item.amount}"
            )

    amounts = [item.amount for item in invoice.line_items]
    line_sum = sum(amounts, Decimal(0)) if amounts and None not in amounts else None
    subtotal = invoice.subtotal
    if line_sum is not None and subtotal is not None and not _close(line_sum, subtotal, tolerance):
        warnings.append(f"line items sum to {line_sum} but subtotal is {subtotal}")

    # Some invoices print no subtotal; the line items stand in for it.
    base = subtotal if subtotal is not None else line_sum
    if base is not None and invoice.total is not None:
        expected_total = base + (invoice.tax or Decimal(0))
        if not _close(expected_total, invoice.total, tolerance):
            warnings.append(f"subtotal + tax = {expected_total} but total is {invoice.total}")

    if invoice.invoice_date and invoice.due_date and invoice.due_date < invoice.invoice_date:
        warnings.append(
            f"due date {invoice.due_date} is before invoice date {invoice.invoice_date}"
        )

    return warnings

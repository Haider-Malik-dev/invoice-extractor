"""Business-rule checks on a normalised invoice.

Nothing here raises. Each failed rule becomes a human-readable warning, and any
warning marks the invoice for review. A wrong total is exactly the kind of thing a
person should look at, but it shouldn't throw away the rest of the extraction.
"""

import re
from datetime import date, timedelta
from decimal import Decimal

from invoicex.normalize import ISO_4217_CODES
from invoicex.schema import Invoice

# Two cents absorbs per-line rounding on typical invoices without hiding real errors.
DEFAULT_TOLERANCE = Decimal("0.02")

# The most a value printed to the cent can differ from the unrounded figure behind it.
HALF_CENT = Decimal("0.005")

# Standard VAT, GST and sales-tax rates are below 30% almost everywhere. A rate above
# this is far more likely to be a misread (a subtotal or total in the tax field) than
# real; a genuine special rate costs a review, not data.
MAX_TAX_RATE = Decimal("0.30")

# Dates outside these limits are far more often a misread year or month than real.
MAX_INVOICE_AGE = timedelta(days=10 * 365)
MAX_PAYMENT_TERM = timedelta(days=365)

REQUIRED_FIELDS = ("vendor_name", "invoice_number", "invoice_date", "total")


def _close(a: Decimal, b: Decimal, tolerance: Decimal) -> bool:
    return abs(a - b) <= tolerance


def _unit_price_rounding(quantity: Decimal, unit_price: Decimal) -> Decimal:
    """How far quantity x unit_price can drift from the line amount because the printed
    unit price was rounded: half a unit in its last decimal place (cents or finer), per
    unit. 1000 x 0.33 against an amount of 333.33 is a rounded price, not a misread."""
    exponent = unit_price.as_tuple().exponent
    places = min(exponent, -2) if isinstance(exponent, int) else -2
    return abs(quantity) * Decimal(5).scaleb(places - 1)


def _implausible_tax(tax: Decimal, base: Decimal, tolerance: Decimal, max_rate: Decimal) -> bool:
    # Signs are compared rather than assumed, so a credit note (negative base and
    # negative tax) passes the same check as an ordinary invoice.
    if tax * base < 0:
        return abs(tax) > tolerance
    return abs(tax) > abs(base) * max_rate + tolerance


def _date_warnings(issued: date, due: date | None, today: date) -> list[str]:
    warnings = []
    # One day of slack, because it can already be tomorrow where the vendor is.
    if issued > today + timedelta(days=1):
        warnings.append(f"invoice date {issued} is in the future")
    elif today - issued > MAX_INVOICE_AGE:
        warnings.append(f"invoice date {issued} is more than 10 years ago")
    if due and due < issued:
        warnings.append(f"due date {due} is before invoice date {issued}")
    elif due and due - issued > MAX_PAYMENT_TERM:
        warnings.append(f"due date {due} is more than a year after invoice date {issued}")
    return warnings


def validate_invoice(
    invoice: Invoice,
    tolerance: Decimal = DEFAULT_TOLERANCE,
    max_tax_rate: Decimal = MAX_TAX_RATE,
    today: date | None = None,
) -> list[str]:
    warnings = [f"missing {name}" for name in REQUIRED_FIELDS if getattr(invoice, name) is None]

    if invoice.currency is None:
        warnings.append("missing currency")
    elif invoice.currency not in ISO_4217_CODES:
        warnings.append(f"unknown currency code {invoice.currency!r}")

    if not invoice.line_items:
        warnings.append("no line items")

    for n, item in enumerate(invoice.line_items, start=1):
        if item.amount is None:
            # Without it the lines can't be added up, so a mistake in another line would pass.
            warnings.append(f"line {n}: no amount")
            continue
        if item.unit_price is None:
            continue  # a flat fee or a discount
        if item.quantity is None:
            # Leaving the quantity out is fine for one of something.
            if not _close(item.unit_price, item.amount, tolerance):
                warnings.append(
                    f"line {n}: no quantity, but unit_price is {item.unit_price} "
                    f"and amount is {item.amount}"
                )
            continue
        expected = item.quantity * item.unit_price
        allowed = tolerance + _unit_price_rounding(item.quantity, item.unit_price)
        if not _close(expected, item.amount, allowed):
            warnings.append(
                f"line {n}: quantity x unit_price = {expected:.2f} but amount is {item.amount}"
            )

    amounts = [item.amount for item in invoice.line_items]
    line_sum = sum(amounts, Decimal(0)) if amounts and None not in amounts else None
    subtotal = invoice.subtotal
    # A subtotal computed before each line was rounded can be off by half a cent per line.
    sum_tolerance = max(tolerance, HALF_CENT * len(amounts))
    if (
        line_sum is not None
        and subtotal is not None
        and not _close(line_sum, subtotal, sum_tolerance)
    ):
        warnings.append(f"line items sum to {line_sum} but subtotal is {subtotal}")

    # Some invoices print no subtotal; the line items stand in for it.
    base = subtotal if subtotal is not None else line_sum
    if base is not None and invoice.total is not None:
        expected_total = base + (invoice.tax or Decimal(0))
        if not _close(expected_total, invoice.total, tolerance):
            warnings.append(f"subtotal + tax = {expected_total} but total is {invoice.total}")

    tax = invoice.tax
    if tax is not None and base and _implausible_tax(tax, base, tolerance, max_tax_rate):
        label = "subtotal" if subtotal is not None else "line items"
        warnings.append(
            f"tax {tax} is {tax / base:.1%} of the {label} {base}; "
            f"expected 0% to {max_tax_rate:.0%}"
        )

    if invoice.invoice_date:
        warnings += _date_warnings(invoice.invoice_date, invoice.due_date, today or date.today())

    return warnings


def _fold(text: str) -> str:
    # "ACME Ltd." and "Acme Ltd", or "INV-0042" and "inv 0042", are the same thing.
    return re.sub(r"[\W_]+", "", text.casefold())


def duplicate_key(invoice: Invoice) -> tuple[str, str, Decimal] | None:
    """Vendor, invoice number and total, folded for comparison. None if any is missing,
    since two invoices that both lack a number say nothing about each other."""
    if not invoice.vendor_name or not invoice.invoice_number or invoice.total is None:
        return None
    vendor, number = _fold(invoice.vendor_name), _fold(invoice.invoice_number)
    if not vendor or not number:
        return None
    # Decimal("100.0") == Decimal("100.00") and they hash the same, so no rescaling needed.
    return vendor, number, invoice.total


class DuplicateChecker:
    """Flags an invoice whose vendor, number and total match one seen earlier in a batch.

    The first copy is treated as the original and passes; each later copy gets a
    warning naming it. That is the usual accounts-payable rule, and it means results
    can be written as each file finishes instead of waiting for the whole batch.
    """

    def __init__(self) -> None:
        self._seen: dict[tuple[str, str, Decimal], str] = {}

    def check(self, invoice: Invoice, source: str) -> list[str]:
        key = duplicate_key(invoice)
        if key is None:
            return []
        first = self._seen.setdefault(key, source)
        if first == source:
            return []
        return [f"possible duplicate of {first}: same vendor, invoice number and total"]

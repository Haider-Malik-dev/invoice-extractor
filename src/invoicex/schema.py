"""Invoice models.

There are two shapes. ``RawInvoice`` is what the model returns: every value is a
string, so amounts never pass through a float and odd formatting can be handled in
Python. ``Invoice`` is the normalised result, with ``Decimal`` money and real dates.
"""

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class RawLineItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str | None
    quantity: str | None
    unit_price: str | None
    amount: str | None


class RawInvoice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vendor_name: str | None
    vendor_address: str | None
    invoice_number: str | None
    invoice_date: str | None
    due_date: str | None
    currency: str | None
    bill_to_name: str | None
    line_items: list[RawLineItem]
    subtotal: str | None
    tax: str | None
    total: str | None


class LineItem(BaseModel):
    description: str | None = None
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    amount: Decimal | None = None


class Invoice(BaseModel):
    vendor_name: str | None = None
    vendor_address: str | None = None
    invoice_number: str | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    currency: str | None = None
    bill_to_name: str | None = None
    line_items: list[LineItem] = Field(default_factory=list)
    subtotal: Decimal | None = None
    tax: Decimal | None = None
    total: Decimal | None = None


class ExtractionResult(BaseModel):
    source: str
    model: str
    invoice: Invoice
    warnings: list[str]
    needs_review: bool


def _text(description: str) -> dict:
    return {"type": ["string", "null"], "description": description}


def _amount(description: str) -> dict:
    return _text(f"{description} Plain decimal with '.' as separator, e.g. 1234.50. No symbols.")


def _object(properties: dict) -> dict:
    # Structured outputs need every property listed as required; absence is expressed as null.
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


# Written by hand rather than generated from RawInvoice so the wire format stays
# minimal (no titles, no $refs). tests/test_extract.py checks the two stay in sync.
INVOICE_JSON_SCHEMA: dict = _object(
    {
        "vendor_name": _text("Name of the company issuing the invoice."),
        "vendor_address": _text("Vendor postal address on one line, parts separated by commas."),
        "invoice_number": _text("Invoice number or reference exactly as printed."),
        "invoice_date": _text("Issue date as YYYY-MM-DD."),
        "due_date": _text("Payment due date as YYYY-MM-DD. Null if not printed."),
        "currency": _text("ISO 4217 code such as USD, EUR, GBP."),
        "bill_to_name": _text("Customer name from the bill-to block."),
        "line_items": {
            "type": "array",
            "items": _object(
                {
                    "description": _text("Item or service description."),
                    "quantity": _amount("Quantity."),
                    "unit_price": _amount("Price per unit."),
                    "amount": _amount("Line total, negative for discounts or credits."),
                }
            ),
        },
        "subtotal": _amount("Subtotal before tax, only if printed."),
        "tax": _amount("Total tax amount, only if printed."),
        "total": _amount("Total amount due."),
    }
)

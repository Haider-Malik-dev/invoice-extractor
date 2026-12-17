from datetime import date
from decimal import Decimal

from invoicex.schema import Invoice, LineItem
from invoicex.validate import validate_invoice


def make_invoice(**overrides: object) -> Invoice:
    fields: dict[str, object] = {
        "vendor_name": "Quillfeather Design Ltd",
        "invoice_number": "26/0147",
        "invoice_date": date(2026, 3, 4),
        "due_date": date(2026, 4, 3),
        "currency": "GBP",
        "line_items": [
            LineItem(
                description="Workshop",
                quantity=Decimal(1),
                unit_price=Decimal("850.00"),
                amount=Decimal("850.00"),
            ),
            LineItem(
                description="Brochures",
                quantity=Decimal(3),
                unit_price=Decimal("33.33"),
                amount=Decimal("99.99"),
            ),
        ],
        "subtotal": Decimal("949.99"),
        "tax": Decimal("190.00"),
        "total": Decimal("1139.99"),
    }
    fields.update(overrides)
    return Invoice(**fields)


def test_consistent_invoice_has_no_warnings() -> None:
    assert validate_invoice(make_invoice()) == []


def test_rounding_within_tolerance_is_accepted() -> None:
    assert validate_invoice(make_invoice(total=Decimal("1140.00"))) == []


def test_line_amount_mismatch() -> None:
    items = make_invoice().line_items
    items[1] = items[1].model_copy(update={"amount": Decimal("109.99")})
    warnings = validate_invoice(
        make_invoice(line_items=items, subtotal=Decimal("959.99"), total=Decimal("1149.99"))
    )
    assert warnings == ["line 2: quantity x unit_price = 99.99 but amount is 109.99"]


def test_subtotal_mismatch() -> None:
    warnings = validate_invoice(make_invoice(subtotal=Decimal("900.00"), total=Decimal("1090.00")))
    assert warnings == ["line items sum to 949.99 but subtotal is 900.00"]


def test_total_mismatch() -> None:
    warnings = validate_invoice(make_invoice(total=Decimal("1200.00")))
    assert warnings == ["subtotal + tax = 1139.99 but total is 1200.00"]


def test_missing_subtotal_falls_back_to_line_sum() -> None:
    assert validate_invoice(make_invoice(subtotal=None)) == []
    assert validate_invoice(make_invoice(subtotal=None, total=Decimal("1000"))) == [
        "subtotal + tax = 1139.99 but total is 1000"
    ]


def test_missing_tax_means_zero() -> None:
    assert validate_invoice(make_invoice(tax=None, total=Decimal("949.99"))) == []


def test_discount_line_without_quantity() -> None:
    items = [*make_invoice().line_items, LineItem(description="Discount", amount=Decimal("-49.99"))]
    invoice = make_invoice(
        line_items=items,
        subtotal=Decimal("900.00"),
        tax=Decimal("180.00"),
        total=Decimal("1080.00"),
    )
    assert validate_invoice(invoice) == []


def test_due_date_before_invoice_date() -> None:
    warnings = validate_invoice(make_invoice(due_date=date(2026, 3, 1)))
    assert warnings == ["due date 2026-03-01 is before invoice date 2026-03-04"]


def test_currency_checks() -> None:
    assert validate_invoice(make_invoice(currency="XYZ")) == ["unknown currency code 'XYZ'"]
    assert validate_invoice(make_invoice(currency=None)) == ["missing currency"]


def test_empty_invoice_reports_everything_missing() -> None:
    warnings = validate_invoice(Invoice())
    assert warnings == [
        "missing vendor_name",
        "missing invoice_number",
        "missing invoice_date",
        "missing total",
        "missing currency",
        "no line items",
    ]

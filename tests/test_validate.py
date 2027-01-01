from datetime import date
from decimal import Decimal

import pytest

from invoicex.schema import Invoice, LineItem
from invoicex.validate import DuplicateChecker, duplicate_key, validate_invoice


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


def test_due_date_on_invoice_date_is_accepted() -> None:
    # "Due on receipt" invoices print the same date twice.
    assert validate_invoice(make_invoice(due_date=date(2026, 3, 4))) == []


def test_due_date_check_skipped_when_a_date_is_missing() -> None:
    assert validate_invoice(make_invoice(due_date=None)) == []
    assert validate_invoice(make_invoice(invoice_date=None)) == ["missing invoice_date"]


def test_rounded_unit_price_is_not_a_line_mismatch() -> None:
    # 1000 units at a printed 0.33 that is really 0.33333...
    item = LineItem(
        description="Labels",
        quantity=Decimal(1000),
        unit_price=Decimal("0.33"),
        amount=Decimal("333.33"),
    )
    invoice = make_invoice(
        line_items=[item], subtotal=Decimal("333.33"), tax=None, total=Decimal("333.33")
    )
    assert validate_invoice(invoice) == []


def test_finer_unit_price_gets_a_tighter_allowance() -> None:
    # A price printed to three places can only be off by 0.0005 per unit.
    item = LineItem(
        description="Labels",
        quantity=Decimal(1000),
        unit_price=Decimal("0.330"),
        amount=Decimal("333.33"),
    )
    invoice = make_invoice(
        line_items=[item], subtotal=Decimal("333.33"), tax=None, total=Decimal("333.33")
    )
    assert validate_invoice(invoice) == [
        "line 1: quantity x unit_price = 330.00 but amount is 333.33"
    ]


def test_a_line_for_one_item_needs_no_quantity() -> None:
    items = make_invoice().line_items
    items[0] = items[0].model_copy(update={"quantity": None})
    assert validate_invoice(make_invoice(line_items=items)) == []


def test_a_line_without_a_unit_price_is_accepted() -> None:
    items = make_invoice().line_items
    items[1] = items[1].model_copy(update={"unit_price": None})
    assert validate_invoice(make_invoice(line_items=items)) == []


def test_missing_line_amount() -> None:
    # The sum of the lines was left unchecked then, so the wrong amount in line 1 went
    # through as "ok" too.
    items = make_invoice().line_items
    items[0] = LineItem(description="Workshop", amount=Decimal("650.00"))
    items[1] = items[1].model_copy(update={"amount": None})
    assert validate_invoice(make_invoice(line_items=items)) == ["line 2: no amount"]


def test_missing_quantity_that_the_amount_gives_away() -> None:
    items = make_invoice().line_items
    items[1] = items[1].model_copy(update={"quantity": None})
    assert validate_invoice(make_invoice(line_items=items)) == [
        "line 2: no quantity, but unit_price is 33.33 and amount is 99.99"
    ]


def test_subtotal_tolerance_grows_with_line_count() -> None:
    # Twelve lines each rounded down by up to half a cent: 0.05 off is plausible.
    items = [LineItem(description=f"Item {n}", amount=Decimal("10.00")) for n in range(12)]
    ok = make_invoice(
        line_items=items, subtotal=Decimal("120.05"), tax=None, total=Decimal("120.05")
    )
    assert validate_invoice(ok) == []

    off = make_invoice(
        line_items=items, subtotal=Decimal("120.10"), tax=None, total=Decimal("120.10")
    )
    assert validate_invoice(off) == ["line items sum to 120.00 but subtotal is 120.10"]


def test_plausible_tax_rates_pass() -> None:
    assert validate_invoice(make_invoice(tax=Decimal("0"), total=Decimal("949.99"))) == []
    # 30% exactly is at the ceiling, not over it.
    assert validate_invoice(make_invoice(tax=Decimal("285.00"), total=Decimal("1234.99"))) == []


def test_tax_rate_above_ceiling() -> None:
    warnings = validate_invoice(make_invoice(tax=Decimal("300.00"), total=Decimal("1249.99")))
    assert warnings == ["tax 300.00 is 31.6% of the subtotal 949.99; expected 0% to 30%"]


def test_total_read_into_tax_field() -> None:
    warnings = validate_invoice(make_invoice(tax=Decimal("1139.99")))
    assert "tax 1139.99 is 120.0% of the subtotal 949.99; expected 0% to 30%" in warnings


def test_negative_tax_on_a_normal_invoice() -> None:
    warnings = validate_invoice(make_invoice(tax=Decimal("-10.00"), total=Decimal("939.99")))
    assert warnings == ["tax -10.00 is -1.1% of the subtotal 949.99; expected 0% to 30%"]


def test_tax_rate_uses_line_sum_without_subtotal() -> None:
    warnings = validate_invoice(
        make_invoice(subtotal=None, tax=Decimal("500.00"), total=Decimal("1449.99"))
    )
    assert warnings == ["tax 500.00 is 52.6% of the line items 949.99; expected 0% to 30%"]


def test_credit_note_tax_rate() -> None:
    item = LineItem(description="Refund", amount=Decimal("-100.00"))
    invoice = make_invoice(
        line_items=[item],
        subtotal=Decimal("-100.00"),
        tax=Decimal("-20.00"),
        total=Decimal("-120.00"),
    )
    assert validate_invoice(invoice) == []


def test_max_tax_rate_is_configurable() -> None:
    invoice = make_invoice(tax=Decimal("380.00"), total=Decimal("1329.99"))
    assert validate_invoice(invoice, max_tax_rate=Decimal("0.40")) == []
    assert len(validate_invoice(invoice)) == 1


def test_duplicate_key_folds_case_and_punctuation() -> None:
    a = make_invoice(vendor_name="Quillfeather Design Ltd.", invoice_number="26/0147")
    b = make_invoice(vendor_name="QUILLFEATHER DESIGN LTD", invoice_number="26 0147")
    assert duplicate_key(a) == duplicate_key(b)
    # Same value, different scale.
    assert duplicate_key(a) == duplicate_key(make_invoice(total=Decimal("1139.990")))


def test_duplicate_key_needs_all_three_fields() -> None:
    assert duplicate_key(make_invoice(invoice_number=None)) is None
    assert duplicate_key(make_invoice(vendor_name="  ")) is None
    assert duplicate_key(make_invoice(total=None)) is None


def test_duplicate_checker_flags_later_copies() -> None:
    checker = DuplicateChecker()
    original = make_invoice()
    assert checker.check(original, "a.pdf") == []
    assert checker.check(make_invoice(invoice_number="26/0148"), "b.pdf") == []
    assert checker.check(make_invoice(total=Decimal("1139.98")), "c.pdf") == []
    assert checker.check(make_invoice(vendor_name="Other Ltd"), "d.pdf") == []
    expected = ["possible duplicate of a.pdf: same vendor, invoice number and total"]
    assert checker.check(make_invoice(), "e.pdf") == expected
    assert checker.check(make_invoice(), "f.pdf") == expected


def test_duplicate_checker_ignores_incomplete_invoices() -> None:
    checker = DuplicateChecker()
    assert checker.check(make_invoice(invoice_number=None), "a.pdf") == []
    assert checker.check(make_invoice(invoice_number=None), "b.pdf") == []


@pytest.mark.parametrize(
    ("dates", "warnings"),
    [
        # A year read as 2062 or 1926, or a due date in 2028, used to pass as ok.
        ({"invoice_date": date(2062, 3, 4), "due_date": None}, ["2062-03-04 is in the future"]),
        ({"invoice_date": date(1926, 3, 4), "due_date": None}, ["1926-03-04 is more than 10"]),
        ({"due_date": date(2028, 4, 3)}, ["2028-04-03 is more than a year after"]),
        ({"due_date": date(2026, 3, 3)}, ["2026-03-03 is before invoice date"]),
        # Dated tomorrow, which it already is further east.
        ({"invoice_date": date(2026, 6, 2), "due_date": None}, []),
        ({"invoice_date": date(2026, 6, 3), "due_date": None}, ["is in the future"]),
        ({"invoice_date": date(2019, 3, 4), "due_date": date(2020, 3, 3)}, []),
    ],
)
def test_dates_that_are_unlikely(dates: dict, warnings: list[str]) -> None:
    found = validate_invoice(make_invoice(**dates), today=date(2026, 6, 1))
    assert len(found) == len(warnings)
    assert all(part in warning for part, warning in zip(warnings, found, strict=True))

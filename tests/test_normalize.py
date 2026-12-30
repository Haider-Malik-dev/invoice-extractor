from datetime import date
from decimal import Decimal

import pytest
from fakes import raw_invoice

from invoicex.normalize import (
    clean_text,
    normalize_currency,
    normalize_invoice,
    parse_amount,
    parse_date,
)
from invoicex.schema import RawInvoice


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1234.56", "1234.56"),
        ("$1,234.56", "1234.56"),
        ("1.234,56 €", "1234.56"),
        ("1 234,56", "1234.56"),
        ("CHF 1'234.50", "1234.50"),
        ("12,50", "12.50"),
        ("1,234", "1234"),
        ("¥12,000", "12000"),
        ("1.234.567", "1234567"),
        ("0.125", "0.125"),
        ("-50.00", "-50.00"),
        ("(50.00)", "-50.00"),
        ("50.00-", "-50.00"),
        ("−19.99", "-19.99"),
        ("$-50.00", "-50.00"),
        ("USD -50.00", "-50.00"),
        ("($50.00)", "-50.00"),
        ("Rs. 450.00", "450.00"),
        ("Fr. 1'234.50", "1234.50"),
        ("1,234.56 Rs.", "1234.56"),
        ("0,125", "0.125"),
        ("1234,567", "1234.567"),
        (".50", "0.50"),
    ],
)
def test_parse_amount(text: str, expected: str) -> None:
    assert parse_amount(text) == Decimal(expected)


@pytest.mark.parametrize("text", ["3", "1234", "12.50", "1234.560"])
def test_parse_amount_keeps_the_printed_precision(text: str) -> None:
    assert str(parse_amount(text)) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("–50.00", "-50.00"),  # en dash, common in typeset documents
        ("€ –50.00", "-50.00"),
        ("50.00–", "-50.00"),
        ("‑50.00", "-50.00"),  # non-breaking hyphen
        ("50,-", "50"),  # a dash in place of the cents is not a sign
        ("CHF 50.–", "50"),
        ("kr 1 250,-", "1250"),
        ("50,- €", "50"),
        ("-50,-", "-50"),
    ],
)
def test_parse_amount_tells_minus_signs_from_other_dashes(text: str, expected: str) -> None:
    assert parse_amount(text) == Decimal(expected)


def test_parse_amount_empty_and_numbers() -> None:
    assert parse_amount(None) is None
    assert parse_amount("  ") is None
    assert parse_amount(3) == Decimal(3)
    assert parse_amount(0.1) == Decimal("0.1")


@pytest.mark.parametrize("text", ["N/A", "see attached", "--", "1,234.56 (2 items)", "12,50 / 3"])
def test_parse_amount_rejects_text(text: str) -> None:
    with pytest.raises(ValueError):
        parse_amount(text)


@pytest.mark.parametrize(
    "text", ["100.00 200.00", "2 10.00", "12.50\n25.00", "12.50 25", "1.234.56", "1,2,3", "0 500"]
)
def test_parse_amount_rejects_digits_that_are_not_one_number(text: str) -> None:
    # A space used to count as grouping wherever it was, so "100.00 200.00" was read as
    # 1000020000 with no warning.
    with pytest.raises(ValueError):
        parse_amount(text)


@pytest.mark.parametrize(
    "text",
    [
        "19%",
        "19.5 %",
        "\u0661\u0669\u066a",
        "1\u00bd",
        "1 \u00be",
        "5k",
        "1.5 million",
        "100.00 CR",
    ],
)
def test_parse_amount_rejects_a_number_that_is_not_the_whole_value(text: str) -> None:
    # These were read as 19, 19.5, 19, 1, 1, 5, 1.5 and 100.
    with pytest.raises(ValueError):
        parse_amount(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [("12 kg", "12"), ("5 m", "5"), ("3 crates", "3"), ("2 cartons", "2"), ("CR 4.50", "4.50")],
)
def test_parse_amount_still_reads_units(text: str, expected: str) -> None:
    assert parse_amount(text) == Decimal(expected)


def test_a_tax_rate_in_the_tax_field_is_not_taken_for_the_tax() -> None:
    # 499.90 + 8.25 is 508.15, so this used to pass every check with a tax of 8.25.
    raw = RawInvoice.model_validate(raw_invoice(tax="8.25%", total="508.15"))
    invoice, warnings = normalize_invoice(raw)
    assert invoice.tax is None
    assert warnings == ["tax: could not read amount '8.25%'"]


@pytest.mark.parametrize("text", ["1 234, 56", "1 234 ,56", "1 234,56"])
def test_parse_amount_ignores_spaces_around_the_decimal_mark(text: str) -> None:
    assert parse_amount(text) == Decimal("1234.56")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-03-04", date(2026, 3, 4)),
        ("2026-03-04T00:00:00", date(2026, 3, 4)),
        ("04/03/2026", date(2026, 3, 4)),  # day-first wins when ambiguous
        ("03/25/2026", date(2026, 3, 25)),  # only valid month-first
        ("04.03.2026", date(2026, 3, 4)),
        ("March 4, 2026", date(2026, 3, 4)),
        ("Mar 4, 2026", date(2026, 3, 4)),
        ("4 March 2026", date(2026, 3, 4)),
        ("4th March 2026", date(2026, 3, 4)),
        ("04-Mar-2026", date(2026, 3, 4)),
    ],
)
def test_parse_date(text: str, expected: date) -> None:
    assert parse_date(text) == expected


def test_parse_date_rejects_garbage() -> None:
    assert parse_date(None) is None
    with pytest.raises(ValueError):
        parse_date("2026-02-30")
    with pytest.raises(ValueError):
        parse_date("next Tuesday")


@pytest.mark.parametrize(
    ("text", "expected"),
    [("usd", "USD"), (" EUR ", "EUR"), ("€", "EUR"), ("£", "GBP"), ("C$", "CAD"), ("$", "$")],
)
def test_normalize_currency(text: str, expected: str) -> None:
    assert normalize_currency(text) == expected


def test_clean_text_joins_lines() -> None:
    assert clean_text("14 Wharf Road\n  Bristol   BS1 4QA \n") == "14 Wharf Road, Bristol BS1 4QA"
    assert clean_text("   ") is None


def test_normalize_invoice_types_and_warnings() -> None:
    raw = RawInvoice.model_validate(raw_invoice(due_date="soon", total="1.234,56"))
    invoice, warnings = normalize_invoice(raw)

    assert invoice.invoice_date == date(2026, 3, 4)
    assert invoice.due_date is None
    assert invoice.total == Decimal("1234.56")
    assert invoice.line_items[0].quantity == Decimal("2.5")
    assert warnings == ["due_date: could not read date 'soon'"]


@pytest.mark.parametrize(
    ("printed", "warnings"),
    [
        (
            "04/03/2026",
            ["invoice_date: '04/03/2026' was read as 2026-03-04 but could be 2026-04-03"],
        ),
        ("4-3-2026", ["invoice_date: '4-3-2026' was read as 2026-03-04 but could be 2026-04-03"]),
        ("03/13/2026", []),  # there is no month 13
        ("04/04/2026", []),
        ("04.03.2026", []),  # dots are only used day-first
        ("2026-03-04", []),
    ],
)
def test_a_date_that_can_be_read_two_ways_gets_a_warning(printed: str, warnings: list[str]) -> None:
    # Day-first was picked without a word, so a US invoice could land a month or more off.
    _, found = normalize_invoice(RawInvoice.model_validate(raw_invoice(invoice_date=printed)))
    assert found == warnings

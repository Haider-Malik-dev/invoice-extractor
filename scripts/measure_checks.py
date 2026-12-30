"""Count how many single misreads the validation rules catch.

    python scripts/measure_checks.py samples/

Takes labelled invoices, puts one mistake at a time into a correct reading, and runs the
rules on the result. Every place a mistake fits is tried once, so there is nothing random
and nothing is sent to a model. The rules are told that today is 30 days after the newest
invoice, so the counts don't depend on when the script runs.

It says how many mistakes of each kind end in a review, not how often a model makes them.
"""

import argparse
import sys
from collections.abc import Callable, Iterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from invoicex.evaluate import load_invoice
from invoicex.normalize import parse_date
from invoicex.schema import Invoice, LineItem
from invoicex.validate import validate_invoice

HEADER_AMOUNTS = ("subtotal", "tax", "total")
LINE_AMOUNTS = ("quantity", "unit_price", "amount")
# Digits that look alike in print, and what each one is taken for.
LOOKALIKE = str.maketrans("0123456789", "8772965131")
OTHER_DOLLAR = {"USD": "CAD", "CAD": "USD", "AUD": "USD"}

Misreads = Iterator[Invoice]


def _with_line(invoice: Invoice, n: int, **values: object) -> Invoice:
    items = list(invoice.line_items)
    items[n] = items[n].model_copy(update=values)
    return invoice.model_copy(update={"line_items": items})


def _amounts(invoice: Invoice) -> Iterator[tuple[Decimal, Callable[[Decimal | None], Invoice]]]:
    """Every printed amount, with a function that puts another value in its place."""
    for name in HEADER_AMOUNTS:
        if (value := getattr(invoice, name)) is not None:
            yield value, lambda new, name=name: invoice.model_copy(update={name: new})
    for n, item in enumerate(invoice.line_items):
        for name in LINE_AMOUNTS:
            if (value := getattr(item, name)) is not None:
                yield value, lambda new, n=n, name=name: _with_line(invoice, n, **{name: new})


def _changed_amounts(invoice: Invoice, change: Callable[[str], Iterator[str]]) -> Misreads:
    for value, put in _amounts(invoice):
        for text in change(str(value)):
            if Decimal(text) != value:
                yield put(Decimal(text))


def _each_digit_misread(text: str) -> Iterator[str]:
    for i, char in enumerate(text):
        if char.isdigit():
            yield text[:i] + char.translate(LOOKALIKE) + text[i + 1 :]


def _each_digit_dropped(text: str) -> Iterator[str]:
    for i, char in enumerate(text):
        shorter = text[:i] + text[i + 1 :]
        if char.isdigit() and any(c.isdigit() for c in shorter):
            yield shorter


def _neighbours_swapped(text: str) -> Iterator[str]:
    for i, (a, b) in enumerate(zip(text, text[1:], strict=False)):
        if a.isdigit() and b.isdigit() and a != b:
            yield text[:i] + b + a + text[i + 2 :]


def _decimal_point_lost(text: str) -> Iterator[str]:
    if "." in text:
        yield text.replace(".", "")


def amount_missed(invoice: Invoice) -> Misreads:
    for _, put in _amounts(invoice):
        yield put(None)


def header_amounts_swapped(invoice: Invoice) -> Misreads:
    for a, b in (("subtotal", "total"), ("tax", "total"), ("subtotal", "tax")):
        first, second = getattr(invoice, a), getattr(invoice, b)
        if first is not None and second is not None and first != second:
            yield invoice.model_copy(update={a: second, b: first})


def line_columns_swapped(invoice: Invoice) -> Misreads:
    for a, b in (("quantity", "unit_price"), ("unit_price", "amount")):
        for n, item in enumerate(invoice.line_items):
            first, second = getattr(item, a), getattr(item, b)
            if first is not None and second is not None and first != second:
                yield _with_line(invoice, n, **{a: second, b: first})


def line_missed(invoice: Invoice) -> Misreads:
    for n in range(len(invoice.line_items)):
        items = [item for k, item in enumerate(invoice.line_items) if k != n]
        yield invoice.model_copy(update={"line_items": items})


def line_read_twice(invoice: Invoice) -> Misreads:
    for n, item in enumerate(invoice.line_items):
        items: list[LineItem] = [*invoice.line_items[: n + 1], item, *invoice.line_items[n + 1 :]]
        yield invoice.model_copy(update={"line_items": items})


def _changed_dates(invoice: Invoice, change: Callable[[str], Iterator[str]]) -> Misreads:
    for name in ("invoice_date", "due_date"):
        value: date | None = getattr(invoice, name)
        if value is None:
            continue
        for text in change(value.isoformat()):
            try:
                other = parse_date(text)
            except ValueError:
                continue  # not a date, so the parser would already have warned
            if other != value:
                yield invoice.model_copy(update={name: other})


def _day_and_month_swapped(text: str) -> Iterator[str]:
    year, month, day = text.split("-")
    yield f"{year}-{day}-{month}"


def wrong_dollar(invoice: Invoice) -> Misreads:
    if invoice.currency in OTHER_DOLLAR:
        yield invoice.model_copy(update={"currency": OTHER_DOLLAR[invoice.currency]})


def vendor_and_customer_swapped(invoice: Invoice) -> Misreads:
    yield invoice.model_copy(
        update={"vendor_name": invoice.bill_to_name, "bill_to_name": invoice.vendor_name}
    )


def invoice_number_misread(invoice: Invoice) -> Misreads:
    for text in _each_digit_misread(invoice.invoice_number or ""):
        yield invoice.model_copy(update={"invoice_number": text})


MISREADS: dict[str, Callable[[Invoice], Misreads]] = {
    "amount: one digit misread": lambda i: _changed_amounts(i, _each_digit_misread),
    "amount: one digit dropped": lambda i: _changed_amounts(i, _each_digit_dropped),
    "amount: two digits swapped": lambda i: _changed_amounts(i, _neighbours_swapped),
    "amount: decimal point lost": lambda i: _changed_amounts(i, _decimal_point_lost),
    "amount: missed": amount_missed,
    "subtotal, tax or total swapped": header_amounts_swapped,
    "two columns of a line swapped": line_columns_swapped,
    "line missed": line_missed,
    "line read twice": line_read_twice,
    "date: one digit misread": lambda i: _changed_dates(i, _each_digit_misread),
    "date: day and month swapped": lambda i: _changed_dates(i, _day_and_month_swapped),
    "wrong kind of dollar": wrong_dollar,
    "vendor and customer swapped": vendor_and_customer_swapped,
    "invoice number: digit misread": invoice_number_misread,
}


def day_of_review(invoices: list[Invoice]) -> date:
    return max(i.invoice_date for i in invoices if i.invoice_date) + timedelta(days=30)


def measure(invoices: list[Invoice]) -> dict[str, tuple[int, int]]:
    """For each kind of misread, how many were flagged and how many were tried."""
    counts = {}
    today = day_of_review(invoices)
    for kind, misreads in MISREADS.items():
        flagged = [
            bool(validate_invoice(wrong, today=today)) for i in invoices for wrong in misreads(i)
        ]
        counts[kind] = (sum(flagged), len(flagged))
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description="Count the misreads the checks catch.")
    parser.add_argument("directory", type=Path, help="folder with labelled invoices (.json)")
    paths = sorted(parser.parse_args().directory.glob("*.json"))
    if not paths:
        print("error: no .json labels in that folder", file=sys.stderr)
        return 1
    invoices = [load_invoice(path) for path in paths]
    today = day_of_review(invoices)
    false_alarms = sum(bool(validate_invoice(invoice, today=today)) for invoice in invoices)
    print(f"{len(invoices)} correct invoices, {false_alarms} of them flagged\n")

    print(f"{'one mistake each':<32}{'flagged':>8}{'tried':>7}{'share':>8}")
    for kind, (flagged, tried) in measure(invoices).items():
        share = f"{flagged / tried:.1%}" if tried else "-"
        print(f"{kind:<32}{flagged:>8}{tried:>7}{share:>8}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

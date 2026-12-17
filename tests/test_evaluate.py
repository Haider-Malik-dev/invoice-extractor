import json
from datetime import date
from decimal import Decimal
from pathlib import Path

from invoicex.evaluate import (
    EvalReport,
    align_line_items,
    compare_invoice,
    evaluate,
    find_labelled_documents,
    format_report,
    load_predictions,
    values_match,
)
from invoicex.schema import Invoice, LineItem

D = Decimal


def item(description: str, qty: str, price: str, amount: str) -> LineItem:
    return LineItem(description=description, quantity=D(qty), unit_price=D(price), amount=D(amount))


TRUTH = Invoice(
    vendor_name="Kessler & Brandt GmbH",
    vendor_address="Lindenstraße 42, 10969 Berlin, Germany",
    invoice_number="RE-4821",
    invoice_date=date(2026, 3, 4),
    due_date=date(2026, 4, 3),
    currency="EUR",
    bill_to_name="Copperleaf Hotels",
    line_items=[
        item("Data pipeline setup", "1", "2400.00", "2400.00"),
        item("Cloud hosting - standard plan", "3", "120.00", "360.00"),
        item("Technical support retainer", "1", "450.00", "450.00"),
    ],
    subtotal=D("3210.00"),
    tax=D("609.90"),
    total=D("3819.90"),
)


def test_values_match_rules() -> None:
    assert values_match("Kessler & Brandt GmbH", "KESSLER AND BRANDT GMBH") is False
    assert values_match("Kessler & Brandt GmbH", "kessler  &  brandt gmbh.")
    assert values_match("Lindenstraße 42, 10969 Berlin", "Lindenstraße 42\n10969 Berlin")
    assert values_match(D("10.00"), D("10.01"))
    assert not values_match(D("10.00"), D("10.02"))
    assert values_match(None, None)
    assert not values_match(D("0"), None)
    assert values_match(date(2026, 3, 4), date(2026, 3, 4))


def test_alignment_handles_reordering_and_extras() -> None:
    predicted = [
        item("Support retainer", "1", "450.00", "450.00"),
        item("Freight", "1", "35.00", "35.00"),
        item("Data pipeline set-up", "1", "2400.00", "2400.00"),
    ]
    assert align_line_items(TRUTH.line_items, predicted) == {0: 2, 2: 0}


def test_perfect_prediction_scores_everything() -> None:
    report = EvalReport()
    compare_invoice(report, "a.pdf", TRUTH, TRUTH.model_copy(deep=True))
    assert report.overall.correct == report.overall.total == 10 + 1 + 3 * 4
    assert report.mismatches == []


def test_partial_prediction() -> None:
    predicted = TRUTH.model_copy(
        update={
            "vendor_name": "KESSLER & BRANDT GMBH",  # case differences are fine
            "due_date": date(2026, 3, 4),
            "total": D("3819.95"),
            "line_items": [TRUTH.line_items[1], TRUTH.line_items[0]],  # one line missed
        }
    )
    report = EvalReport()
    compare_invoice(report, "a.pdf", TRUTH, predicted)

    assert report.scores["vendor_name"].correct == 1
    assert report.scores["due_date"].correct == 0
    assert report.scores["total"].correct == 0
    assert report.scores["line_items.count"].correct == 0
    assert report.scores["line_items.amount"].correct == 2
    assert report.scores["line_items.amount"].total == 3
    assert {m.field for m in report.mismatches} == {
        "due_date",
        "total",
        "line_items.count",
        "line 3 description",
        "line 3 quantity",
        "line 3 unit_price",
        "line 3 amount",
    }


def test_failed_extraction_counts_as_wrong() -> None:
    report = EvalReport()
    compare_invoice(report, "a.pdf", TRUTH, None)
    assert report.failed == ["a.pdf"]
    assert report.overall.correct == 0
    assert report.overall.total == 23


def test_evaluate_from_predictions_file(tmp_path: Path) -> None:
    for name in ("a", "b", "c"):
        (tmp_path / f"{name}.pdf").write_bytes(b"%PDF-1.4")
        (tmp_path / f"{name}.json").write_text(TRUTH.model_dump_json(), encoding="utf-8")
    predictions = tmp_path / "preds.jsonl"
    records = [
        {"source": "elsewhere/a.pdf", "invoice": TRUTH.model_dump(mode="json")},
        {"source": "b.pdf", "error": "rate limited"},
    ]
    predictions.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    report, skipped = evaluate(find_labelled_documents(tmp_path), load_predictions(predictions))
    assert report.documents == 2
    assert report.failed == ["b.pdf"]
    assert skipped == ["c.pdf"]
    assert report.overall.correct == 23
    assert report.overall.total == 46

    table = format_report(report)
    assert "overall" in table
    assert "50.0%" in table

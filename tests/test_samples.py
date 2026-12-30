import importlib.util
from datetime import date
from pathlib import Path

import pytest
from fakes import ROOT, SAMPLES

from invoicex.evaluate import find_labelled_documents, load_invoice
from invoicex.validate import validate_invoice


def load_generator():
    spec = importlib.util.spec_from_file_location(
        "make_samples", ROOT / "scripts" / "make_samples.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("truth", sorted(SAMPLES.glob("*.json")), ids=lambda p: p.stem)
def test_committed_ground_truth_is_consistent(truth: Path) -> None:
    invoice = load_invoice(truth)
    assert validate_invoice(invoice, today=date(2026, 11, 15)) == []
    assert truth.with_suffix(".pdf").exists()


def test_samples_cover_the_awkward_cases() -> None:
    invoices = [load_invoice(p) for p in sorted(SAMPLES.glob("*.json"))]
    assert 15 <= len(invoices) <= 20
    assert any(i.tax is None for i in invoices)
    assert any(i.due_date is None for i in invoices)
    assert any(i.subtotal is None for i in invoices)
    assert any(item.amount < 0 for i in invoices for item in i.line_items)
    assert {len(i.line_items) for i in invoices} >= {1, 12}
    assert len({i.currency for i in invoices}) >= 6
    assert len(list(SAMPLES.glob("*.png"))) >= 2


def test_generator_reproduces_committed_samples(tmp_path: Path) -> None:
    generator = load_generator()
    written = generator.generate(tmp_path, png_samples=())

    assert all(p.read_bytes().startswith(b"%PDF-") for p in written)
    for truth in sorted(SAMPLES.glob("*.json")):
        regenerated = (tmp_path / truth.name).read_text(encoding="utf-8")
        assert regenerated == truth.read_text(encoding="utf-8"), truth.name


def test_every_sample_document_has_a_label() -> None:
    documents = [p for p in SAMPLES.iterdir() if p.suffix in (".pdf", ".png")]
    assert len(find_labelled_documents(SAMPLES)) == len(documents)

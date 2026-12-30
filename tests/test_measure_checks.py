import importlib.util
from decimal import Decimal

import pytest
from fakes import ROOT, SAMPLES

from invoicex.evaluate import load_invoice


def load_script():
    spec = importlib.util.spec_from_file_location(
        "measure_checks", ROOT / "scripts" / "measure_checks.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


measure_checks = load_script()
INVOICE = load_invoice(SAMPLES / "invoice_13.json")


@pytest.mark.parametrize("kind", measure_checks.MISREADS)
def test_every_misread_differs_from_the_invoice(kind: str) -> None:
    usd = INVOICE.model_copy(update={"currency": "USD"})
    misreads = list(measure_checks.MISREADS[kind](usd))
    assert misreads
    assert all(wrong != usd for wrong in misreads)


def test_a_mistake_is_put_in_one_place_only() -> None:
    wrong = next(measure_checks.MISREADS["amount: one digit misread"](INVOICE))
    assert wrong.subtotal == Decimal("73235.06")
    assert wrong.model_copy(update={"subtotal": INVOICE.subtotal}) == INVOICE


def test_measure_counts_what_the_rules_flag() -> None:
    counts = measure_checks.measure([INVOICE])
    assert counts["line missed"] == (3, 3)
    # quantity x unit price is the same either way round, so only the other three show.
    assert counts["two columns of a line swapped"] == (3, 6)
    assert counts["vendor and customer swapped"] == (0, 1)

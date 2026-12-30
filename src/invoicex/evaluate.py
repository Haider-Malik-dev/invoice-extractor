"""Field-level accuracy of extracted invoices against labelled ground truth."""

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from difflib import SequenceMatcher
from pathlib import Path

from pydantic import ValidationError

from invoicex.errors import InputError
from invoicex.extract import SUPPORTED_SUFFIXES
from invoicex.schema import Invoice, LineItem

HEADER_FIELDS = (
    "vendor_name",
    "vendor_address",
    "invoice_number",
    "invoice_date",
    "due_date",
    "currency",
    "bill_to_name",
    "subtotal",
    "tax",
    "total",
)
LINE_FIELDS = ("description", "quantity", "unit_price", "amount")
MONEY_TOLERANCE = Decimal("0.01")

# An exact description match, or one matching number plus a partly similar
# description. Below this, a predicted line is treated as unmatched.
MIN_PAIR_SCORE = 1.0


def normalize_text(value: str) -> str:
    return " ".join(re.sub(r"[\W_]+", " ", value.casefold()).split())


def values_match(expected: object, predicted: object) -> bool:
    if expected is None or predicted is None:
        return expected is None and predicted is None
    if isinstance(expected, Decimal) and isinstance(predicted, Decimal):
        return abs(expected - predicted) <= MONEY_TOLERANCE
    if isinstance(expected, str) and isinstance(predicted, str):
        return normalize_text(expected) == normalize_text(predicted)
    return expected == predicted


def _pair_score(expected: LineItem, predicted: LineItem) -> float:
    similarity = SequenceMatcher(
        None,
        normalize_text(expected.description or ""),
        normalize_text(predicted.description or ""),
    ).ratio()
    numbers = sum(
        values_match(getattr(expected, name), getattr(predicted, name))
        for name in ("quantity", "unit_price", "amount")
    )
    return similarity + numbers


def align_line_items(expected: list[LineItem], predicted: list[LineItem]) -> dict[int, int]:
    """Pair ground-truth lines with predicted lines, best-scoring pairs first.

    Greedy rather than optimal assignment: invoices have a handful of lines and good
    pairs score far above bad ones, so greedy picks the same pairs in practice.
    Returns {expected_index: predicted_index}.
    """
    candidates = [
        (score, i, j)
        for i, exp in enumerate(expected)
        for j, pred in enumerate(predicted)
        if (score := _pair_score(exp, pred)) >= MIN_PAIR_SCORE
    ]
    candidates.sort(key=lambda c: (-c[0], c[1], c[2]))
    pairs: dict[int, int] = {}
    used: set[int] = set()
    for _, i, j in candidates:
        if i not in pairs and j not in used:
            pairs[i] = j
            used.add(j)
    return pairs


@dataclass
class FieldScore:
    correct: int = 0
    total: int = 0

    @property
    def accuracy(self) -> float:
        return self.correct / self.total if self.total else 0.0


@dataclass
class Mismatch:
    document: str
    field: str
    expected: object
    predicted: object


@dataclass
class EvalReport:
    scores: dict[str, FieldScore] = field(default_factory=dict)
    mismatches: list[Mismatch] = field(default_factory=list)
    documents: int = 0
    failed: list[str] = field(default_factory=list)

    def record(self, key: str, ok: bool, mismatch: Mismatch) -> None:
        score = self.scores.setdefault(key, FieldScore())
        score.total += 1
        if ok:
            score.correct += 1
        else:
            self.mismatches.append(mismatch)

    @property
    def overall(self) -> FieldScore:
        return FieldScore(
            correct=sum(s.correct for s in self.scores.values()),
            total=sum(s.total for s in self.scores.values()),
        )


def compare_invoice(
    report: EvalReport, document: str, expected: Invoice, predicted: Invoice | None
) -> None:
    """Score one document. A failed extraction (None) counts every field as wrong."""
    report.documents += 1
    if predicted is None:
        report.failed.append(document)

    for name in HEADER_FIELDS:
        exp = getattr(expected, name)
        got = getattr(predicted, name) if predicted else None
        ok = predicted is not None and values_match(exp, got)
        report.record(name, ok, Mismatch(document, name, exp, got))

    exp_items = expected.line_items
    got_items = predicted.line_items if predicted else []
    count_ok = predicted is not None and len(exp_items) == len(got_items)
    report.record(
        "line_items.count",
        count_ok,
        Mismatch(document, "line_items.count", len(exp_items), len(got_items)),
    )

    pairs = align_line_items(exp_items, got_items)
    for i, item in enumerate(exp_items):
        other = got_items[pairs[i]] if i in pairs else None
        for name in LINE_FIELDS:
            exp = getattr(item, name)
            got = getattr(other, name) if other else None
            ok = other is not None and values_match(exp, got)
            report.record(
                f"line_items.{name}", ok, Mismatch(document, f"line {i + 1} {name}", exp, got)
            )


def find_labelled_documents(directory: Path) -> list[tuple[Path, Path]]:
    """Documents that have a ground-truth JSON file with the same stem."""
    pairs = []
    for path in sorted(directory.iterdir()):
        truth = path.with_suffix(".json")
        if path.suffix.lower() in SUPPORTED_SUFFIXES and truth.exists():
            pairs.append((path, truth))
    return pairs


def load_invoice(path: Path) -> Invoice:
    return Invoice.model_validate_json(path.read_text(encoding="utf-8"))


def load_predictions(path: Path) -> dict[str, Invoice | None]:
    """Read a batch JSONL file, keyed by file name. Error records map to None."""
    try:
        # Not splitlines(): it would also cut a record at a U+2028 inside a printed name.
        lines = path.read_text(encoding="utf-8").split("\n")
    except UnicodeDecodeError as exc:
        raise InputError(f"{path} is not UTF-8 text") from exc

    predictions: dict[str, Invoice | None] = {}
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            name = Path(record["source"]).name
            invoice = record.get("invoice")
            predictions[name] = Invoice.model_validate(invoice) if invoice else None
        except ValidationError as exc:
            raise InputError(
                f"{path}, line {number}: the invoice has {exc.error_count()} invalid fields"
            ) from exc
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise InputError(
                f"{path}, line {number}: not a batch result; expected the .jsonl file "
                "that `batch` or `extract --out` writes"
            ) from exc
    return predictions


def evaluate(
    labelled: list[tuple[Path, Path]], predictions: dict[str, Invoice | None]
) -> tuple[EvalReport, list[str]]:
    """Score every labelled document that has a prediction; return the skipped names too."""
    report = EvalReport()
    skipped = []
    for document, truth in labelled:
        if document.name not in predictions:
            skipped.append(document.name)
            continue
        compare_invoice(report, document.name, load_invoice(truth), predictions[document.name])
    return report, skipped


def _show(value: object) -> str:
    if value is None:
        return "null"
    return repr(value) if isinstance(value, str) else str(value)


def format_report(report: EvalReport, show_mismatches: bool = False) -> str:
    lines = [f"documents: {report.documents}   failed extractions: {len(report.failed)}", ""]
    width = max([len(key) for key in report.scores] + [len("overall")])
    lines.append(f"{'field':<{width}}  {'correct':>7}  {'total':>5}  {'accuracy':>8}")
    lines.append(f"{'-' * width}  {'-' * 7}  {'-' * 5}  {'-' * 8}")
    rows = [*report.scores.items(), ("overall", report.overall)]
    for key, score in rows:
        lines.append(
            f"{key:<{width}}  {score.correct:>7}  {score.total:>5}  {score.accuracy:>8.1%}"
        )
    if show_mismatches and report.mismatches:
        lines += ["", "mismatches:"]
        lines += [f"  {document}: extraction failed" for document in report.failed]
        for m in report.mismatches:
            if m.document not in report.failed:
                got, want = _show(m.predicted), _show(m.expected)
                lines.append(f"  {m.document}  {m.field}: expected {want}, got {got}")
    return "\n".join(lines)

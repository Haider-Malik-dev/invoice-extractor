"""Run extraction over many files without letting one bad file stop the rest."""

import csv
import json
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from invoicex.errors import ExtractionError
from invoicex.extract import SUPPORTED_SUFFIXES, InvoiceExtractor
from invoicex.schema import ExtractionResult
from invoicex.validate import DuplicateChecker

log = logging.getLogger(__name__)

OUTPUT_SUFFIXES = (".jsonl", ".csv")

CSV_FIELDS = (
    "source",
    "status",
    "reasons",
    "vendor_name",
    "invoice_number",
    "invoice_date",
    "due_date",
    "currency",
    "bill_to_name",
    "line_items",
    "subtotal",
    "tax",
    "total",
)

# Columns copied from the document or its file name. A vendor name like "=HYPERLINK(...)"
# would run as a formula when the CSV is opened in a spreadsheet, so these get a leading
# quote. Currency is here because a code that isn't recognised is kept as it was read.
_FREE_TEXT_FIELDS = (
    "source",
    "reasons",
    "vendor_name",
    "invoice_number",
    "currency",
    "bill_to_name",
)
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value: str) -> str:
    return "'" + value if value.startswith(_FORMULA_PREFIXES) else value


@dataclass
class BatchRecord:
    source: str
    result: ExtractionResult | None = None
    error: str | None = None

    @property
    def status(self) -> str:
        """ok, needs_review or failed."""
        if self.result is None:
            return "failed"
        return "needs_review" if self.result.needs_review else "ok"

    @property
    def reasons(self) -> list[str]:
        """Why the status isn't ok: the validation warnings, or the error."""
        if self.result is None:
            return [self.error or "unknown error"]
        return list(self.result.warnings)

    def to_json(self) -> dict[str, Any]:
        # The same keys on every row, so a consumer never has to branch on success.
        return {
            "source": self.source,
            "status": self.status,
            "reasons": self.reasons,
            "model": self.result.model if self.result else None,
            "invoice": self.result.invoice.model_dump(mode="json") if self.result else None,
        }

    def to_csv_row(self) -> dict[str, Any]:
        row: dict[str, Any] = {
            "source": self.source,
            "status": self.status,
            "reasons": "; ".join(self.reasons),
        }
        if self.result is not None:
            invoice = self.result.invoice.model_dump(mode="json")
            row.update({k: v for k, v in invoice.items() if k in CSV_FIELDS})
            row["line_items"] = len(self.result.invoice.line_items)
        for name in _FREE_TEXT_FIELDS:
            if isinstance(row.get(name), str):
                row[name] = _csv_safe(row[name])
        return row


def find_documents(directory: Path) -> list[Path]:
    return sorted(
        p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES
    )


@contextmanager
def record_writer(path: Path | None) -> Iterator[Callable[[BatchRecord], None]]:
    """Yield a function that appends one record to `path`, as JSONL or CSV by suffix.
    Each row is flushed as it is written, so an interrupted run keeps what it finished."""
    if path is None:
        yield lambda record: None
        return
    suffix = path.suffix.lower()
    if suffix not in OUTPUT_SUFFIXES:
        raise ValueError(f"{path}: output must end in .jsonl or .csv")

    with path.open("w", encoding="utf-8", newline="") as fh:
        if suffix == ".csv":
            writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
            writer.writeheader()

            def write(record: BatchRecord) -> None:
                writer.writerow(record.to_csv_row())
                fh.flush()
        else:

            def write(record: BatchRecord) -> None:
                fh.write(json.dumps(record.to_json(), ensure_ascii=False) + "\n")
                fh.flush()

        yield write


def run_batch(
    extractor: InvoiceExtractor,
    paths: list[Path],
    out_path: Path | None = None,
    progress: Callable[[int, int, BatchRecord], None] | None = None,
    check_duplicates: bool = True,
) -> list[BatchRecord]:
    """Extract each file in turn and append each record to `out_path` as it finishes.

    With `check_duplicates`, an invoice matching an earlier one in the batch on vendor,
    number and total gets a warning and is marked for review.
    """
    records = []
    duplicates = DuplicateChecker()
    with record_writer(out_path) as write:
        for n, path in enumerate(paths, start=1):
            try:
                record = BatchRecord(str(path), result=extractor.extract_file(path))
            except ExtractionError as exc:
                record = BatchRecord(str(path), error=str(exc))
            except Exception as exc:
                # A bug triggered by one odd file shouldn't cost the rest of the batch.
                log.exception("unexpected error while extracting %s", path)
                record = BatchRecord(str(path), error=f"unexpected error: {exc!r}")

            result = record.result
            if check_duplicates and result is not None:
                found = duplicates.check(result.invoice, record.source)
                if found:
                    record.result = result.model_copy(
                        update={"warnings": [*result.warnings, *found], "needs_review": True}
                    )

            records.append(record)
            write(record)
            if progress:
                progress(n, len(paths), record)
    return records


def write_csv(records: list[BatchRecord], path: Path) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for record in records:
            writer.writerow(record.to_csv_row())

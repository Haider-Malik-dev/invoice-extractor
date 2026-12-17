"""Run extraction over many files without letting one bad file stop the rest."""

import csv
import json
import logging
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from invoicex.errors import ExtractionError
from invoicex.extract import SUPPORTED_SUFFIXES, InvoiceExtractor
from invoicex.schema import ExtractionResult

log = logging.getLogger(__name__)

CSV_FIELDS = (
    "source",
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
    "needs_review",
    "warnings",
    "error",
)


@dataclass
class BatchRecord:
    source: str
    result: ExtractionResult | None = None
    error: str | None = None

    def to_json(self) -> dict[str, Any]:
        if self.result is not None:
            return self.result.model_dump(mode="json")
        return {"source": self.source, "error": self.error}

    def to_csv_row(self) -> dict[str, Any]:
        row: dict[str, Any] = {"source": self.source, "error": self.error or ""}
        if self.result is not None:
            invoice = self.result.invoice.model_dump(mode="json")
            row.update({k: v for k, v in invoice.items() if k in CSV_FIELDS})
            row["line_items"] = len(self.result.invoice.line_items)
            row["needs_review"] = self.result.needs_review
            row["warnings"] = "; ".join(self.result.warnings)
        return row


def find_documents(directory: Path) -> list[Path]:
    return sorted(
        p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES
    )


def run_batch(
    extractor: InvoiceExtractor,
    paths: list[Path],
    jsonl_path: Path | None = None,
    progress: Callable[[int, int, BatchRecord], None] | None = None,
) -> list[BatchRecord]:
    """Extract each file in turn. Results are appended to the JSONL file as they finish,
    so an interrupted run keeps everything done so far."""
    records = []
    sink = jsonl_path.open("w", encoding="utf-8") if jsonl_path else nullcontext()
    with sink as out:
        for n, path in enumerate(paths, start=1):
            try:
                record = BatchRecord(str(path), result=extractor.extract_file(path))
            except ExtractionError as exc:
                record = BatchRecord(str(path), error=str(exc))
            except Exception as exc:
                # A bug triggered by one odd file shouldn't cost the rest of the batch.
                log.exception("unexpected error while extracting %s", path)
                record = BatchRecord(str(path), error=f"unexpected error: {exc!r}")
            records.append(record)
            if out is not None:
                out.write(json.dumps(record.to_json(), ensure_ascii=False) + "\n")
                out.flush()
            if progress:
                progress(n, len(paths), record)
    return records


def write_csv(records: list[BatchRecord], path: Path) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for record in records:
            writer.writerow(record.to_csv_row())

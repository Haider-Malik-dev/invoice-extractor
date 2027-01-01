"""Run extraction over many files without letting one bad file stop the rest."""

import csv
import json
import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from typing import Any

from invoicex.errors import BatchStoppedError, ExtractionError, InputError, LLMError
from invoicex.extract import SUPPORTED_SUFFIXES, InvoiceExtractor
from invoicex.schema import ExtractionResult
from invoicex.validate import DuplicateChecker

log = logging.getLogger(__name__)

OUTPUT_SUFFIXES = (".jsonl", ".csv")

# Errors that don't depend on the file: a rejected key, no credit, no access, no such model.
SAME_FOR_EVERY_FILE = frozenset({401, 402, 403, 404})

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


def load_finished(path: Path) -> list[BatchRecord]:
    """The extracted invoices in the JSONL file of an earlier run. Failed files are left out,
    and so is a last line that was cut off when the run stopped."""
    lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
    finished = []
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if row["status"] == "failed":
                continue
            result = ExtractionResult(
                source=row["source"],
                model=row["model"],
                invoice=row["invoice"],
                warnings=row["reasons"],
                needs_review=row["status"] == "needs_review",
            )
        except (ValueError, KeyError, TypeError) as exc:
            if number == len(lines):
                continue
            raise InputError(f"{path}, line {number}: not a batch result") from exc
        finished.append(BatchRecord(result.source, result=result))
    return finished


def _holds_invoices(path: Path) -> bool:
    """False if a results file is empty or only lists files that failed."""
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", errors="replace", newline="") as fh:
            return any(row.get("status") != "failed" for row in csv.DictReader(fh))
    try:
        return bool(load_finished(path))
    except InputError:
        return True  # some other file, which is no reason to lose it


def set_aside(path: Path) -> Path | None:
    """Rename results.jsonl to results.1.jsonl, or the next free number, if it holds invoices.

    Every invoice in it cost an API call, so a second run with the same --out must not be able
    to wipe them out. Returns the new name, or None if there was nothing to keep.
    """
    if not path.is_file() or not _holds_invoices(path):
        return None
    for n in count(1):
        target = path.with_name(f"{path.stem}.{n}{path.suffix}")
        if not target.exists():
            path.rename(target)
            return target


def find_documents(directory: Path) -> list[Path]:
    return sorted(
        p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES
    )


def find_skipped(directory: Path) -> list[Path]:
    """What `find_documents` leaves out and a person might not expect: other kinds of files and
    subfolders. Labels (a .json next to a document of the same name) and hidden files don't
    count."""
    documents = find_documents(directory)
    labels = {p.with_suffix(".json") for p in documents}
    taken = {*documents, *labels}
    return sorted(p for p in directory.iterdir() if p not in taken and not p.name.startswith("."))


@contextmanager
def record_writer(path: Path | None) -> Iterator[Callable[[BatchRecord], None]]:
    """Yield a function that appends one record to `path`, as JSONL or CSV by suffix.
    Each row is flushed as it is written, so an interrupted run keeps what it finished.
    The folder is created if it is missing."""
    if path is None:
        yield lambda record: None
        return
    suffix = path.suffix.lower()
    if suffix not in OUTPUT_SUFFIXES:
        raise ValueError(f"{path}: output must end in .jsonl or .csv")

    path.parent.mkdir(parents=True, exist_ok=True)
    # Without the mark at the start, Excel takes a CSV for the legacy Windows code page and
    # shows "Müller" as "MÃ¼ller".
    encoding = "utf-8-sig" if suffix == ".csv" else "utf-8"
    with path.open("w", encoding=encoding, newline="") as fh:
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
    csv_path: Path | None = None,
    progress: Callable[[int, int, BatchRecord], None] | None = None,
    check_duplicates: bool = True,
    finished: Sequence[BatchRecord] = (),
    known: Sequence[Path] = (),
) -> list[BatchRecord]:
    """Extract each file in turn and append each record to `out_path` and `csv_path` as it
    finishes. Both are opened first, so a path that can't be written costs no API calls.

    With `check_duplicates`, an invoice matching an earlier one in the batch on vendor,
    number and total gets a warning and is marked for review. `finished` holds records from
    an earlier run: they are written first, unchanged, and new files are compared with them.
    `known` names the JSONL files of other batches to compare with; their rows aren't copied.

    Invoices that are already in `out_path` and not in `finished` are kept under another name.

    Raises BatchStoppedError at an error that the remaining files would run into as well.
    """
    records = []
    duplicates = DuplicateChecker()
    for path in known:
        for record in load_finished(path):
            if record.result is not None:
                # With the file name, so the same document run again counts as a repeat too.
                duplicates.check(record.result.invoice, f"{record.source} in {path}")
    if out_path is not None and not finished and (kept := set_aside(out_path)):
        log.warning("%s already held invoices; they are now in %s", out_path, kept)
    # The CSV first: if it can't be opened, the results already in `out_path` are still there.
    with record_writer(csv_path) as write_csv, record_writer(out_path) as write:
        for record in finished:
            if record.result is not None:
                duplicates.check(record.result.invoice, record.source)
            records.append(record)
            write(record)
            write_csv(record)

        for n, path in enumerate(paths, start=1):
            try:
                record = BatchRecord(str(path), result=extractor.extract_file(path))
            except ExtractionError as exc:
                if isinstance(exc, LLMError) and exc.status_code in SAME_FOR_EVERY_FILE:
                    raise BatchStoppedError(
                        f"stopped after {n - 1} of {len(paths)} files: {exc}"
                    ) from exc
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
            write_csv(record)
            if progress:
                progress(n, len(paths), record)
    return records

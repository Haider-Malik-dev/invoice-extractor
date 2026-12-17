import argparse
import logging
import sys
from dataclasses import replace
from pathlib import Path

from invoicex.batch import BatchRecord, find_documents, run_batch, write_csv
from invoicex.errors import ExtractionError
from invoicex.evaluate import evaluate, find_labelled_documents, format_report, load_predictions
from invoicex.extract import InvoiceExtractor
from invoicex.llm import EFFORT_LEVELS, LLMSettings, create_client


def directory(value: str) -> Path:
    path = Path(value)
    if not path.is_dir():
        raise argparse.ArgumentTypeError(f"{value} is not a directory")
    return path


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--model", help="Claude model id (default: $LLM_MODEL or claude-opus-5-5)")
    common.add_argument(
        "--effort", choices=EFFORT_LEVELS, help="effort level (default: $LLM_EFFORT or medium)"
    )
    common.add_argument("-v", "--verbose", action="store_true", help="log debug output")

    parser = argparse.ArgumentParser(
        prog="invoicex", description="Extract structured data from invoice PDFs and images."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("extract", parents=[common], help="extract one invoice and print JSON")
    p.add_argument("file", type=Path)

    p = sub.add_parser("batch", parents=[common], help="extract every invoice in a directory")
    p.add_argument("directory", type=directory)
    p.add_argument("--out", type=Path, default=Path("results.jsonl"), help="JSONL output path")
    p.add_argument("--csv", type=Path, help="also write a one-row-per-invoice CSV")

    p = sub.add_parser("eval", parents=[common], help="score extractions against ground truth")
    p.add_argument("directory", type=directory, help="directory of documents with .json labels")
    p.add_argument(
        "--predictions", type=Path, help="score an existing batch JSONL instead of calling the API"
    )
    p.add_argument("--show-mismatches", action="store_true", help="list every wrong field")
    return parser


def make_extractor(args: argparse.Namespace) -> InvoiceExtractor:
    settings = LLMSettings.from_env()
    if args.model:
        settings = replace(settings, model=args.model)
    if args.effort:
        settings = replace(settings, effort=args.effort)
    return InvoiceExtractor(client=create_client(), settings=settings)


def print_progress(n: int, total: int, record: BatchRecord) -> None:
    name = Path(record.source).name
    if record.error:
        status = f"FAILED: {record.error}"
    elif record.result and record.result.needs_review:
        status = f"needs review ({len(record.result.warnings)} warnings)"
    else:
        status = "ok"
    print(f"[{n}/{total}] {name}: {status}", file=sys.stderr)


def cmd_extract(args: argparse.Namespace) -> int:
    result = make_extractor(args).extract_file(args.file)
    print(result.model_dump_json(indent=2))
    return 0


def cmd_batch(args: argparse.Namespace) -> int:
    paths = find_documents(args.directory)
    if not paths:
        print(f"error: no PDF or image files in {args.directory}", file=sys.stderr)
        return 1
    records = run_batch(make_extractor(args), paths, jsonl_path=args.out, progress=print_progress)
    if args.csv:
        write_csv(records, args.csv)

    failed = sum(r.error is not None for r in records)
    review = sum(bool(r.result and r.result.needs_review) for r in records)
    print(
        f"{len(records)} files: {len(records) - failed} extracted "
        f"({review} need review), {failed} failed. Results in {args.out}",
        file=sys.stderr,
    )
    return 1 if failed else 0


def cmd_eval(args: argparse.Namespace) -> int:
    labelled = find_labelled_documents(args.directory)
    if not labelled:
        print(f"error: no labelled documents in {args.directory}", file=sys.stderr)
        return 1

    if args.predictions:
        predictions = load_predictions(args.predictions)
    else:
        paths = [doc for doc, _ in labelled]
        records = run_batch(make_extractor(args), paths, progress=print_progress)
        predictions = {Path(r.source).name: r.result.invoice if r.result else None for r in records}

    report, skipped = evaluate(labelled, predictions)
    print(format_report(report, show_mismatches=args.show_mismatches))
    if skipped:
        print(f"\n{len(skipped)} labelled documents had no prediction: {', '.join(skipped)}")
    return 0


COMMANDS = {"extract": cmd_extract, "batch": cmd_batch, "eval": cmd_eval}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        return COMMANDS[args.command](args)
    except ExtractionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

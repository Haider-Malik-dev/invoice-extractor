import argparse
import logging
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from invoicex.batch import (
    OUTPUT_SUFFIXES,
    BatchRecord,
    find_documents,
    find_skipped,
    load_finished,
    run_batch,
)
from invoicex.errors import BatchStoppedError, ExtractionError
from invoicex.evaluate import evaluate, find_labelled_documents, format_report, load_predictions
from invoicex.extract import InvoiceExtractor
from invoicex.llm import EFFORT_LEVELS, LLMSettings, create_client

MAX_NAMES = 10  # how many skipped files to name before "and n more"
CTRL_C = 130  # the exit status a shell gives a program that was stopped with Ctrl+C


def directory(value: str) -> Path:
    path = Path(value)
    if not path.is_dir():
        raise argparse.ArgumentTypeError(f"{value} is not a directory")
    return path


def output_file(value: str) -> Path:
    path = Path(value)
    if path.suffix.lower() not in OUTPUT_SUFFIXES:
        raise argparse.ArgumentTypeError(f"{value} must end in .jsonl or .csv")
    return path


def csv_file(value: str) -> Path:
    path = Path(value)
    if path.suffix.lower() != ".csv":
        raise argparse.ArgumentTypeError(f"{value} must end in .csv")
    return path


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--model", help="Claude model id (default: $LLM_MODEL or claude-opus-5-5)")
    common.add_argument(
        "--effort", choices=EFFORT_LEVELS, help="effort level (default: $LLM_EFFORT or medium)"
    )
    common.add_argument("-v", "--verbose", action="store_true", help="log debug output")

    against = argparse.ArgumentParser(add_help=False)
    against.add_argument(
        "--known",
        type=Path,
        action="append",
        default=[],
        metavar="JSONL",
        help="also look for duplicates of the invoices in the .jsonl file of an earlier batch; "
        "can be given more than once",
    )

    parser = argparse.ArgumentParser(
        prog="invoicex", description="Extract structured data from invoice PDFs and images."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "extract",
        parents=[common, against],
        help="extract one invoice, or every invoice in a directory",
    )
    p.add_argument("path", type=Path, help="a PDF or image, or a directory of them")
    p.add_argument(
        "--out",
        type=output_file,
        help="write one row per invoice with its status and reasons (.jsonl or .csv); "
        "required for a directory",
    )

    p = sub.add_parser(
        "batch", parents=[common, against], help="extract every invoice in a directory"
    )
    p.add_argument("directory", type=directory)
    p.add_argument(
        "--out",
        type=output_file,
        default=Path("results.jsonl"),
        help="output path, .jsonl or .csv (default: results.jsonl)",
    )
    p.add_argument("--csv", type=csv_file, help="also write a one-row-per-invoice CSV")
    p.add_argument(
        "--resume",
        action="store_true",
        help="keep the invoices already in --out and only extract missing and failed files",
    )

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


def documents_in(directory: Path) -> list[Path]:
    """The invoices in a folder. Says on stderr what else is in there and won't be read, so a
    scan saved as .tiff doesn't go missing without a word."""
    skipped = find_skipped(directory)
    if skipped:
        names = [f"{p.name}/" if p.is_dir() else p.name for p in skipped[:MAX_NAMES]]
        more = f" and {len(skipped) - MAX_NAMES} more" if len(skipped) > MAX_NAMES else ""
        print(
            f"skipped {', '.join(names)}{more}: only PDF, PNG, JPEG, GIF and WebP files directly "
            "in the folder are read",
            file=sys.stderr,
        )
    return find_documents(directory)


def how_to_carry_on(args: argparse.Namespace, out: Path) -> str:
    text = f"The results so far are in {out}."
    if out.suffix.lower() == ".jsonl":
        command = "the same command" if args.command == "batch" else "`batch` with the same options"
        text += f" To carry on, run {command} and --resume."
    return text


def run_and_report(
    args: argparse.Namespace,
    paths: list[Path],
    out: Path,
    csv: Path | None = None,
    finished: Sequence[BatchRecord] = (),
) -> int:
    done = 0

    def progress(n: int, total: int, record: BatchRecord) -> None:
        nonlocal done
        done = n
        print_progress(n, total, record)

    extractor = make_extractor(args)
    try:
        records = run_batch(
            extractor,
            paths,
            out_path=out,
            csv_path=csv,
            progress=progress,
            finished=finished,
            known=args.known,
        )
    except BatchStoppedError as exc:
        print(f"error: {exc}\n{how_to_carry_on(args, out)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(
            f"stopped after {done} of {len(paths)} files\n{how_to_carry_on(args, out)}",
            file=sys.stderr,
        )
        return CTRL_C
    failed = sum(r.error is not None for r in records)
    review = sum(bool(r.result and r.result.needs_review) for r in records)
    print(
        f"{len(records)} files: {len(records) - failed} extracted "
        f"({review} need review), {failed} failed. Results in {out}",
        file=sys.stderr,
    )
    return 1 if failed else 0


def cmd_extract(args: argparse.Namespace) -> int:
    if args.out is None:
        if args.known:
            print("error: --known needs --out", file=sys.stderr)
            return 1
        if args.path.is_dir():
            print("error: --out is required when extracting a directory", file=sys.stderr)
            return 1
        result = make_extractor(args).extract_file(args.path)
        print(result.model_dump_json(indent=2))
        return 0

    paths = documents_in(args.path) if args.path.is_dir() else [args.path]
    if not paths:
        print(f"error: no PDF or image files in {args.path}", file=sys.stderr)
        return 1
    return run_and_report(args, paths, args.out)


def cmd_batch(args: argparse.Namespace) -> int:
    paths = documents_in(args.directory)
    if not paths:
        print(f"error: no PDF or image files in {args.directory}", file=sys.stderr)
        return 1
    finished: list[BatchRecord] = []
    if args.resume:
        if args.out.suffix.lower() != ".jsonl":
            print("error: --resume needs a .jsonl file as --out", file=sys.stderr)
            return 1
        if args.out.exists():
            finished = load_finished(args.out)
            done = {Path(r.source).resolve() for r in finished}
            paths = [p for p in paths if p.resolve() not in done]
            print(
                f"{len(finished)} already extracted in {args.out}, {len(paths)} to do",
                file=sys.stderr,
            )

    # `--out r.csv --csv r.csv` asks for one file, not for two writers on it.
    csv = args.csv if args.csv and args.csv.resolve() != args.out.resolve() else None
    return run_and_report(args, paths, args.out, csv, finished)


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
    # A redirected stdout on Windows uses a legacy code page that can't hold every character
    # an invoice may contain, and the JSON output should be UTF-8 anyway.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        return COMMANDS[args.command](args)
    except (ExtractionError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("stopped", file=sys.stderr)
        return CTRL_C


if __name__ == "__main__":
    sys.exit(main())

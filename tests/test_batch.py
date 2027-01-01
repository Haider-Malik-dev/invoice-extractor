import csv
import io
import json
import sys
from pathlib import Path

import pytest
from fakes import MINIMAL_PDF, ROOT, FakeClient, fake_response, raw_invoice

from invoicex import cli
from invoicex.batch import find_documents, record_writer, run_batch
from invoicex.errors import LLMError
from invoicex.extract import InvoiceExtractor
from invoicex.llm import LLMSettings


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


@pytest.fixture
def docs(tmp_path: Path) -> Path:
    folder = tmp_path / "in"
    folder.mkdir()
    for name in ("a.pdf", "b.pdf", "c.pdf", "d.pdf"):
        (folder / name).write_bytes(MINIMAL_PDF)
    (folder / "notes.txt").write_text("not an invoice")
    return folder


def test_one_failure_does_not_stop_the_batch(docs: Path, tmp_path: Path) -> None:
    client = FakeClient(
        fake_response(raw_invoice()),
        LLMError("rate limited", 429),
        RuntimeError("bug in some parser"),
        fake_response(raw_invoice(total="999.00")),
    )
    extractor = InvoiceExtractor(client=client, settings=LLMSettings())
    out = tmp_path / "results.jsonl"

    paths = find_documents(docs)
    assert [p.name for p in paths] == ["a.pdf", "b.pdf", "c.pdf", "d.pdf"]
    csv_path = tmp_path / "results.csv"
    records = run_batch(extractor, paths, out_path=out, csv_path=csv_path)

    assert [r.error is None for r in records] == [True, False, False, True]
    assert records[1].error == "rate limited"
    assert "bug in some parser" in records[2].error
    assert records[3].result.needs_review
    assert [r.status for r in records] == ["ok", "failed", "failed", "needs_review"]

    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 4
    assert lines[0]["status"] == "ok"
    assert lines[0]["reasons"] == []
    assert lines[0]["invoice"]["total"] == "541.14"
    assert lines[1] == {
        "source": str(paths[1]),
        "status": "failed",
        "reasons": ["rate limited"],
        "model": None,
        "invoice": None,
    }
    assert lines[3]["reasons"][0].startswith("subtotal + tax")

    rows = read_csv(csv_path)
    assert rows[0]["line_items"] == "2"
    assert rows[0]["status"] == "ok"
    assert rows[0]["reasons"] == ""
    assert rows[2]["status"] == "failed"
    assert rows[2]["reasons"].startswith("unexpected error")
    assert rows[3]["status"] == "needs_review"
    assert rows[3]["reasons"].startswith("subtotal + tax")


@pytest.mark.parametrize(
    ("status", "error"), [(401, "the API rejected the key"), (404, "model: claude-opus-55")]
)
def test_an_error_that_every_file_would_get_stops_the_batch(
    docs: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
    error: str,
) -> None:
    # With a wrong key or a typing mistake in --model, every invoice in the folder was sent
    # and refused, one after the other.
    client = FakeClient(fake_response(raw_invoice()), LLMError(error, status))
    monkeypatch.setattr(cli, "create_client", lambda: client)
    out = tmp_path / "out.jsonl"

    assert cli.main(["batch", str(docs), "--out", str(out)]) == 1

    assert len(client.calls) == 2
    assert f"error: stopped after 1 of 4 files: {error}" in capsys.readouterr().err
    [done] = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert (Path(done["source"]).name, done["status"]) == ("a.pdf", "ok")


@pytest.mark.parametrize(
    ("command", "advice"),
    [
        ("batch", "run the same command and --resume"),
        ("extract", "run `batch` with the same options and --resume"),
    ],
)
def test_ctrl_c_says_how_to_carry_on(
    docs: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    advice: str,
) -> None:
    # It ended in a traceback, with nothing about the finished files or --resume.
    first = FakeClient(fake_response(raw_invoice()), KeyboardInterrupt())
    monkeypatch.setattr(cli, "create_client", lambda: first)
    out = tmp_path / "out.jsonl"

    assert cli.main([command, str(docs), "--out", str(out)]) == 130

    printed = capsys.readouterr().err
    assert "stopped after 1 of 4 files" in printed
    assert f"The results so far are in {out}. To carry on, {advice}." in printed
    # That does carry on: three files are left.
    second = FakeClient(*[fake_response(raw_invoice(invoice_number=f"N{n}")) for n in range(3)])
    monkeypatch.setattr(cli, "create_client", lambda: second)
    assert cli.main(["batch", str(docs), "--out", str(out), "--resume"]) == 0
    assert len(out.read_text(encoding="utf-8").splitlines()) == 4


def test_ctrl_c_during_an_eval_is_not_a_traceback(
    docs: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (docs / "a.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(cli, "create_client", lambda: FakeClient(KeyboardInterrupt()))
    assert cli.main(["eval", str(docs)]) == 130
    assert capsys.readouterr().err == "stopped\n"


def test_cli_batch_exit_code(docs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(*[fake_response(raw_invoice())] * 3, LLMError("server error", 500))
    monkeypatch.setattr(cli, "create_client", lambda: client)
    out = tmp_path / "out.jsonl"

    code = cli.main(["batch", str(docs), "--out", str(out), "--csv", str(tmp_path / "out.csv")])
    assert code == 1
    assert len(out.read_text(encoding="utf-8").splitlines()) == 4


def test_cli_batch_creates_missing_output_folders(
    docs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `--csv` used to be opened only after every file had been extracted and paid for.
    client = FakeClient(*[fake_response(raw_invoice(invoice_number=f"N{n}")) for n in range(4)])
    monkeypatch.setattr(cli, "create_client", lambda: client)
    out, csv_path = tmp_path / "new" / "out.jsonl", tmp_path / "other" / "out.csv"

    assert cli.main(["batch", str(docs), "--out", str(out), "--csv", str(csv_path)]) == 0
    assert len(out.read_text(encoding="utf-8").splitlines()) == 4
    assert [row["invoice_number"] for row in read_csv(csv_path)] == ["N0", "N1", "N2", "N3"]


def test_cli_batch_finds_an_unwritable_output_before_any_api_call(
    docs: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = FakeClient()
    monkeypatch.setattr(cli, "create_client", lambda: client)
    # A folder with that name; a CSV open in Excel on Windows fails the same way.
    taken = tmp_path / "taken.csv"
    taken.mkdir()

    args = ["batch", str(docs), "--out", str(tmp_path / "o.jsonl"), "--csv", str(taken)]
    assert cli.main(args) == 1
    assert "error: " in capsys.readouterr().err
    assert client.calls == []


def test_cli_batch_with_the_same_csv_twice_writes_it_once(
    docs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient(*[fake_response(raw_invoice(invoice_number=f"N{n}")) for n in range(4)])
    monkeypatch.setattr(cli, "create_client", lambda: client)
    out = str(tmp_path / "r.csv")
    assert cli.main(["batch", str(docs), "--out", out, "--csv", out]) == 0
    assert [row["invoice_number"] for row in read_csv(Path(out))] == ["N0", "N1", "N2", "N3"]


@pytest.mark.parametrize("suffix", [".jsonl", ".csv"])
def test_a_second_run_does_not_wipe_out_the_first(
    docs: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture, suffix: str
) -> None:
    # `batch` writes to results.jsonl unless it is told otherwise. The invoices of October, each
    # one paid for, were gone as soon as the run for November started.
    out = tmp_path / f"results{suffix}"

    def run(number: str) -> None:
        client = FakeClient(fake_response(raw_invoice(invoice_number=number)))
        extractor = InvoiceExtractor(client=client, settings=LLMSettings())
        run_batch(extractor, [docs / "a.pdf"], out_path=out)

    for number in ("OCT-1", "NOV-1", "DEC-1"):
        run(number)

    assert "DEC-1" in out.read_text(encoding="utf-8")
    assert "OCT-1" in (tmp_path / f"results.1{suffix}").read_text(encoding="utf-8")
    assert "NOV-1" in (tmp_path / f"results.2{suffix}").read_text(encoding="utf-8")
    assert "results.2" in caplog.text


@pytest.mark.parametrize("suffix", [".jsonl", ".csv"])
def test_a_run_in_which_everything_failed_leaves_nothing_to_keep(
    docs: Path, tmp_path: Path, suffix: str
) -> None:
    out = tmp_path / f"results{suffix}"
    for _ in range(2):
        client = FakeClient(LLMError("rate limited", 429))
        extractor = InvoiceExtractor(client=client, settings=LLMSettings())
        run_batch(extractor, [docs / "a.pdf"], out_path=out)
    assert [p.name for p in tmp_path.glob("results*")] == [out.name]


def test_resume_extracts_only_missing_and_failed_files(
    docs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, csv_path = tmp_path / "out.jsonl", tmp_path / "out.csv"
    args = ["batch", str(docs), "--out", str(out), "--csv", str(csv_path), "--resume"]
    first = FakeClient(
        fake_response(raw_invoice(vendor_name="Drukarnia Łódź")),
        LLMError("rate limited", 429),
        fake_response(raw_invoice(invoice_number="N3", due_date="2026-03-01")),
        fake_response(raw_invoice(invoice_number="N4")),
    )
    monkeypatch.setattr(cli, "create_client", lambda: first)
    assert cli.main(args) == 1  # nothing to resume yet, so this is an ordinary run
    a, b, c, d = out.read_text(encoding="utf-8").splitlines()
    # As if the run had been killed while writing the last row.
    out.write_text("\n".join([a, b, c, d[:40]]), encoding="utf-8")

    second = FakeClient(
        fake_response(raw_invoice(vendor_name="Drukarnia Łódź")),  # b.pdf repeats a.pdf
        fake_response(raw_invoice(invoice_number="N4")),
    )
    monkeypatch.setattr(cli, "create_client", lambda: second)
    assert cli.main(args) == 0

    assert len(second.calls) == 2
    lines = out.read_text(encoding="utf-8").splitlines()
    assert lines[:2] == [a, c]  # kept rows are unchanged
    new = [json.loads(line) for line in lines[2:]]
    assert [Path(row["source"]).name for row in new] == ["b.pdf", "d.pdf"]
    assert new[0]["reasons"][0].startswith("possible duplicate of")
    assert [Path(row["source"]).name for row in read_csv(csv_path)] == [
        "a.pdf",
        "c.pdf",
        "b.pdf",
        "d.pdf",
    ]


def test_resume_keeps_the_results_when_the_csv_cannot_be_written(
    docs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient(*[fake_response(raw_invoice(invoice_number=f"N{n}")) for n in range(4)])
    monkeypatch.setattr(cli, "create_client", lambda: client)
    out, taken = tmp_path / "out.jsonl", tmp_path / "taken.csv"
    taken.mkdir()
    args = ["batch", str(docs), "--out", str(out), "--resume"]
    assert cli.main(args) == 0
    before = out.read_text(encoding="utf-8")

    assert cli.main([*args, "--csv", str(taken)]) == 1
    assert out.read_text(encoding="utf-8") == before


def test_resume_refuses_files_it_cannot_continue(
    docs: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = FakeClient()
    monkeypatch.setattr(cli, "create_client", lambda: client)
    assert cli.main(["batch", str(docs), "--out", str(tmp_path / "r.csv"), "--resume"]) == 1
    assert "--resume needs a .jsonl file" in capsys.readouterr().err

    notes = tmp_path / "notes.jsonl"
    notes.write_text("my notes\nmore notes\n", encoding="utf-8")
    assert cli.main(["batch", str(docs), "--out", str(notes), "--resume"]) == 1
    assert "line 1: not a batch result" in capsys.readouterr().err
    assert notes.read_text(encoding="utf-8") == "my notes\nmore notes\n"
    assert client.calls == []


def test_cli_eval_on_handmade_predictions(capsys: pytest.CaptureFixture[str]) -> None:
    predictions = ROOT / "examples" / "handmade_predictions.jsonl"
    code = cli.main(["eval", str(ROOT / "samples"), "--predictions", str(predictions)])
    output = capsys.readouterr().out

    assert code == 0
    assert "documents: 5" in output
    assert "failed extractions: 1" in output
    assert "had no prediction" in output


def test_cli_eval_with_missing_predictions_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["eval", str(ROOT / "samples"), "--predictions", str(tmp_path / "nope.jsonl")]
    assert cli.main(args) == 1
    assert "nope.jsonl" in capsys.readouterr().err


def test_duplicates_are_flagged_across_the_batch(docs: Path, tmp_path: Path) -> None:
    client = FakeClient(
        fake_response(raw_invoice()),
        fake_response(raw_invoice(invoice_number="INV-2026-0043")),
        # Same vendor, number and total as a.pdf, written a little differently.
        fake_response(raw_invoice(vendor_name="HARBORLINE ANALYTICS LLC.", total="541.140")),
        fake_response(raw_invoice()),
    )
    extractor = InvoiceExtractor(client=client, settings=LLMSettings())
    paths = find_documents(docs)
    out = tmp_path / "results.jsonl"
    records = run_batch(extractor, paths, out_path=out)

    assert [r.status for r in records] == ["ok", "ok", "needs_review", "needs_review"]
    expected = f"possible duplicate of {paths[0]}: same vendor, invoice number and total"
    assert records[2].reasons == [expected]
    assert records[3].reasons == [expected]
    # The file written as the batch ran carries the duplicate warning too.
    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert lines[3]["status"] == "needs_review"
    assert lines[3]["reasons"] == [expected]


def test_invoices_from_earlier_batches_count_as_seen(
    docs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(out: str, *numbers: str, extra: tuple[str, ...] = ()) -> list[dict]:
        client = FakeClient(*[fake_response(raw_invoice(invoice_number=n)) for n in numbers])
        monkeypatch.setattr(cli, "create_client", lambda: client)
        path = tmp_path / out
        assert cli.main(["batch", str(docs), "--out", str(path), *extra]) == 0
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    october, november = tmp_path / "october.jsonl", tmp_path / "november.jsonl"
    run("october.jsonl", "1", "2", "3", "4")
    run("november.jsonl", "5", "6", "7", "8")
    # Reading the same a.pdf once more is a repeat too.
    both = ("--known", str(october), "--known", str(november))
    rows = run("december.jsonl", "1", "9", "10", "11", extra=both)
    a = docs / "a.pdf"
    assert [row["status"] for row in rows] == ["needs_review", "ok", "ok", "ok"]
    assert rows[0]["reasons"] == [
        f"possible duplicate of {a} in {october}: same vendor, invoice number and total"
    ]

    rows = run("january.jsonl", "1", "7", "12", "13", extra=("--known", str(november)))
    assert [row["status"] for row in rows] == ["ok", "needs_review", "ok", "ok"]
    assert rows[1]["reasons"] == [
        f"possible duplicate of {docs / 'c.pdf'} in {november}: "
        "same vendor, invoice number and total"
    ]
    assert len(rows) == 4  # the earlier results are compared with, not copied


def test_a_known_file_that_cannot_be_used_stops_the_batch_first(
    docs: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = FakeClient()
    monkeypatch.setattr(cli, "create_client", lambda: client)
    out = tmp_path / "out.jsonl"
    out.write_text("earlier results", encoding="utf-8")
    missing = tmp_path / "nope.jsonl"
    assert cli.main(["batch", str(docs), "--out", str(out), "--known", str(missing)]) == 1
    assert "nope.jsonl" in capsys.readouterr().err
    assert client.calls == []
    assert out.read_text(encoding="utf-8") == "earlier results"


def test_duplicate_check_can_be_turned_off(docs: Path) -> None:
    client = FakeClient(*[fake_response(raw_invoice())] * 4)
    extractor = InvoiceExtractor(client=client, settings=LLMSettings())
    records = run_batch(extractor, find_documents(docs), check_duplicates=False)
    assert {r.status for r in records} == {"ok"}


def test_files_that_are_not_read_are_named(
    docs: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # A folder with a .tiff scan in it used to give a clean run that never mentioned the scan.
    (docs / "scan-0412.tiff").write_bytes(b"II*\x00")
    (docs / "september").mkdir()
    (docs / "a.json").write_text("{}")  # the label of a.pdf
    (docs / ".DS_Store").write_bytes(b"")
    client = FakeClient(*[fake_response(raw_invoice(invoice_number=str(n))) for n in range(4)])
    monkeypatch.setattr(cli, "create_client", lambda: client)

    assert cli.main(["batch", str(docs), "--out", str(tmp_path / "r.jsonl")]) == 0
    first_line = capsys.readouterr().err.splitlines()[0]
    assert first_line.startswith("skipped notes.txt, scan-0412.tiff, september/: only PDF")


def test_a_long_list_of_skipped_files_is_cut(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for n in range(30):
        (tmp_path / f"scan{n:02}.tiff").write_bytes(b"II*\x00")
    assert cli.main(["extract", str(tmp_path), "--out", str(tmp_path / "r.csv")]) == 1
    printed = capsys.readouterr().err
    assert "scan09.tiff and 20 more: only PDF" in printed
    assert "no PDF or image files" in printed


def test_csv_says_that_it_is_utf8_and_jsonl_stays_plain(docs: Path, tmp_path: Path) -> None:
    # Excel opened the CSV as cp1252, so accented vendor names came out as mojibake. JSON must
    # not start with the mark: most parsers refuse it.
    client = FakeClient(fake_response(raw_invoice(vendor_name="Müller & Söhne")))
    extractor = InvoiceExtractor(client=client, settings=LLMSettings())
    out, csv_path = tmp_path / "r.jsonl", tmp_path / "r.csv"
    run_batch(extractor, [docs / "a.pdf"], out_path=out, csv_path=csv_path)

    assert csv_path.read_bytes().startswith("\ufeffsource,".encode())
    assert csv_path.read_bytes().count("\ufeff".encode()) == 1
    assert read_csv(csv_path)[0]["vendor_name"] == "Müller & Söhne"
    assert out.read_bytes().startswith(b"{")


def test_csv_output_neutralises_formulas(docs: Path, tmp_path: Path) -> None:
    client = FakeClient(
        fake_response(raw_invoice(vendor_name='=HYPERLINK("http://example.com","x")')),
        fake_response(
            raw_invoice(invoice_number="+1-555", bill_to_name="@SUM(A1)", total="-541.14")
        ),
    )
    extractor = InvoiceExtractor(client=client, settings=LLMSettings())
    out = tmp_path / "results.csv"
    run_batch(extractor, find_documents(docs)[:2], out_path=out)

    rows = read_csv(out)
    assert rows[0]["vendor_name"] == """'=HYPERLINK("http://example.com","x")"""
    assert rows[1]["invoice_number"] == "'+1-555"
    assert rows[1]["bill_to_name"] == "'@SUM(A1)"
    # Only text columns are escaped; a negative amount stays a number.
    assert rows[1]["total"] == "-541.14"


def test_csv_output_neutralises_formulas_in_file_names_and_currency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `extract .` gives bare file names, and an unknown currency is kept as printed.
    monkeypatch.chdir(tmp_path)
    Path("=1+1.pdf").write_bytes(MINIMAL_PDF)
    client = FakeClient(fake_response(raw_invoice(currency='=HYPERLINK("HTTP://EXAMPLE.COM")')))
    extractor = InvoiceExtractor(client=client, settings=LLMSettings())
    out = tmp_path / "results.csv"
    run_batch(extractor, find_documents(Path(".")), out_path=out)

    [row] = read_csv(out)
    assert row["source"] == "'=1+1.pdf"
    assert row["currency"] == """'=HYPERLINK("HTTP://EXAMPLE.COM")"""


def test_record_writer_rejects_other_suffixes(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="jsonl or .csv"), record_writer(tmp_path / "out.json"):
        pass


def test_cli_extract_directory_to_csv(
    docs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient(
        fake_response(raw_invoice()),
        fake_response(raw_invoice(due_date="2026-03-01", invoice_number="INV-2")),
        LLMError("server error", 500),
        fake_response(raw_invoice(invoice_number="INV-3")),
    )
    monkeypatch.setattr(cli, "create_client", lambda: client)
    out = tmp_path / "results.csv"

    code = cli.main(["extract", str(docs), "--out", str(out)])

    assert code == 1  # one file failed
    rows = read_csv(out)
    assert [Path(r["source"]).name for r in rows] == ["a.pdf", "b.pdf", "c.pdf", "d.pdf"]
    assert [r["status"] for r in rows] == ["ok", "needs_review", "failed", "ok"]
    assert rows[1]["reasons"] == "due date 2026-03-01 is before invoice date 2026-03-04"
    assert rows[2]["reasons"] == "server error"
    assert rows[2]["total"] == ""


def test_cli_extract_directory_to_jsonl(
    docs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeClient(*[fake_response(raw_invoice(invoice_number=f"N{n}")) for n in range(4)])
    monkeypatch.setattr(cli, "create_client", lambda: client)
    out = tmp_path / "results.jsonl"

    assert cli.main(["extract", str(docs), "--out", str(out)]) == 0
    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [line["status"] for line in lines] == ["ok"] * 4
    assert lines[0]["invoice"]["invoice_number"] == "N0"


def test_cli_extract_one_file_with_out(
    docs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "create_client", lambda: FakeClient(fake_response(raw_invoice())))
    out = tmp_path / "one.jsonl"
    assert cli.main(["extract", str(docs / "a.pdf"), "--out", str(out)]) == 0
    assert len(out.read_text(encoding="utf-8").splitlines()) == 1


def test_cli_extract_one_file_prints_json(
    docs: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "create_client", lambda: FakeClient(fake_response(raw_invoice())))
    assert cli.main(["extract", str(docs / "a.pdf")]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["invoice"]["total"] == "541.14"
    assert body["needs_review"] is False


def test_redirected_json_is_utf8(docs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # On Windows, `invoicex extract a.pdf > a.json` gives Python a cp1252 stdout. That used to
    # crash on a name like this one, after the API call had been paid for.
    client = FakeClient(fake_response(raw_invoice(vendor_name="Drukarnia Łódź")))
    monkeypatch.setattr(cli, "create_client", lambda: client)
    written = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(written, encoding="cp1252"))

    assert cli.main(["extract", str(docs / "a.pdf")]) == 0
    sys.stdout.flush()
    result = json.loads(written.getvalue().decode("utf-8"))
    assert result["invoice"]["vendor_name"] == "Drukarnia Łódź"


def test_cli_extract_directory_needs_out(
    docs: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient()
    monkeypatch.setattr(cli, "create_client", lambda: client)
    assert cli.main(["extract", str(docs)]) == 1
    assert "--out is required" in capsys.readouterr().err
    assert client.calls == []


def test_cli_rejects_unknown_output_format(docs: Path, tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["extract", str(docs), "--out", str(tmp_path / "results.xlsx")])
    assert exc.value.code == 2


def test_cli_extract_empty_directory(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["extract", str(tmp_path), "--out", str(tmp_path / "r.csv")]) == 1
    assert "no PDF or image files" in capsys.readouterr().err

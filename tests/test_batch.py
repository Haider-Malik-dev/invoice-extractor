import csv
import json
from pathlib import Path

import pytest
from fakes import MINIMAL_PDF, ROOT, FakeClient, fake_response, raw_invoice

from invoicex import cli
from invoicex.batch import find_documents, run_batch, write_csv
from invoicex.errors import LLMError
from invoicex.extract import InvoiceExtractor
from invoicex.llm import LLMSettings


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
    records = run_batch(extractor, paths, jsonl_path=out)

    assert [r.error is None for r in records] == [True, False, False, True]
    assert records[1].error == "rate limited"
    assert "bug in some parser" in records[2].error
    assert records[3].result.needs_review

    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 4
    assert lines[0]["invoice"]["total"] == "541.14"
    assert lines[1] == {"source": str(paths[1]), "error": "rate limited"}

    csv_path = tmp_path / "results.csv"
    write_csv(records, csv_path)
    with csv_path.open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[0]["line_items"] == "2"
    assert rows[0]["needs_review"] == "False"
    assert rows[2]["error"].startswith("unexpected error")
    assert rows[3]["warnings"].startswith("subtotal + tax")


def test_cli_batch_exit_code(docs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient(*[fake_response(raw_invoice())] * 3, LLMError("server error", 500))
    monkeypatch.setattr(cli, "create_client", lambda: client)
    out = tmp_path / "out.jsonl"

    code = cli.main(["batch", str(docs), "--out", str(out), "--csv", str(tmp_path / "out.csv")])
    assert code == 1
    assert len(out.read_text(encoding="utf-8").splitlines()) == 4


def test_cli_eval_on_handmade_predictions(capsys: pytest.CaptureFixture[str]) -> None:
    predictions = ROOT / "examples" / "handmade_predictions.jsonl"
    code = cli.main(["eval", str(ROOT / "samples"), "--predictions", str(predictions)])
    output = capsys.readouterr().out

    assert code == 0
    assert "documents: 5" in output
    assert "failed extractions: 1" in output
    assert "had no prediction" in output

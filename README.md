# invoice-extractor

Pulls structured data out of invoice PDFs and images using Claude, checks it against
basic accounting rules, and measures field-level accuracy against labelled samples.

You give it a document. It sends the file to Claude with a JSON schema, parses the
reply into a typed `Invoice` (money as `Decimal`, dates as dates), runs the checks, and
returns the invoice with a list of warnings and a `needs_review` flag. There is a CLI for
single files, batches and evaluation, and a small FastAPI service.

## How it works

```mermaid
flowchart LR
    A[PDF or image] --> B[Input checks<br/>magic bytes, size]
    B --> C[Claude<br/>structured output]
    C --> D[RawInvoice<br/>every value a string]
    D --> E[Normalise<br/>Decimal, date, ISO 4217]
    E --> F[Business rules]
    F --> G[ExtractionResult<br/>invoice, warnings, needs_review]
```

| Module | Job |
| --- | --- |
| `extract.py` | file checks, prompt, the pipeline above |
| `llm.py` | the only code that calls the Anthropic API |
| `schema.py` | Pydantic models and the JSON schema sent to the API |
| `normalize.py` | string to `Decimal` / `date` / currency code |
| `validate.py` | business rules, returns warnings |
| `evaluate.py` | field-level comparison against ground truth |
| `batch.py`, `cli.py`, `api.py` | interfaces |

## Quickstart

Requires Python 3.12+.

```bash
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

pytest                               # runs offline, no API key needed
```

To run real extractions, set `ANTHROPIC_API_KEY` in your environment. `.env.example`
lists the variables the tool reads; the CLI does not load `.env` files itself, but
`docker run --env-file .env` does.

| Variable | Default | |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | (none) | required for extraction |
| `LLM_MODEL` | `claude-opus-5-5` | any Claude model that supports structured outputs |
| `LLM_EFFORT` | `medium` | `low`, `medium`, `high`, `xhigh`, `max` |

## Usage

### CLI

```bash
# one file, JSON to stdout
invoicex extract samples/invoice_01.pdf

# a directory: one row per invoice with its status and reasons, JSONL or CSV by suffix
invoicex extract samples/ --out results.jsonl
invoicex extract samples/ --out results.csv

# both formats from one run
invoicex batch samples/ --out results.jsonl --csv results.csv

# carry on after an interruption, or try the failed files again
invoicex batch samples/ --out results.jsonl --resume

# also flag invoices that an earlier batch already had
invoicex batch december/ --out december.jsonl --known october.jsonl --known november.jsonl

# extract every labelled sample and score it
invoicex eval samples/

# score an existing batch run without calling the API again
invoicex eval samples/ --predictions results.jsonl --show-mismatches
```

`--model` and `--effort` override the environment on any command. `extract DIR` and
`batch` exit with status 1 if any file failed, so they can gate a script; an invoice that
only needs review does not change the exit status.

Only PDF, PNG, JPEG, GIF and WebP files directly in the folder are read. Anything else in
there, such as a `.tiff` scan or a subfolder, is named on stderr before the run starts:

```
skipped notes.txt, scan-0412.tiff, september/: only PDF, PNG, JPEG, GIF and WebP files directly in the folder are read
```

### Batch output

Every row has the same keys whether or not the file was extracted:

| Field | |
| --- | --- |
| `source` | the file path |
| `status` | `ok`, `needs_review` or `failed` |
| `reasons` | the validation warnings, or the error for a failed file; empty when `ok` |
| `model` | the model that answered; null for a failed file (JSONL only) |
| `invoice` | the extracted invoice, as in the output schema below; null for a failed file (JSONL only) |

The CSV has `source`, `status`, `reasons` (joined with `; `), the header fields, and
`line_items` as a count. It starts with a UTF-8 byte order mark, so that Excel shows
accented names correctly; in Python, read it with `encoding="utf-8-sig"`. Rows are written
and flushed as each file finishes, so an interrupted run keeps what it finished and says how
to carry on. File names and text copied from the document (vendor, invoice number, currency,
bill-to name, reasons) get a leading `'` in the CSV if they start with `=`, `+`, `-` or `@`,
so a spreadsheet shows them instead of running them as a formula.

A new run never overwrites invoices. If the `--out` file already holds some, it is renamed first,
`results.jsonl` to `results.1.jsonl` and so on, and the run says so. The `--csv` file is
replaced, because everything in it is in the JSONL file too.

`batch --resume` reads the JSONL file given as `--out`, keeps the invoices in it and makes API
calls only for files that failed or aren't there yet. Kept rows come first in the new file.
A file is recognised by its path, so an invoice that was replaced under the same name isn't
extracted again.

A JSONL file from either command can be passed to `invoicex eval --predictions`.

### HTTP API

```bash
uvicorn invoicex.api:app --reload
curl -F "file=@samples/invoice_01.pdf" http://localhost:8000/extract
curl http://localhost:8000/health
```

Or with Docker:

```bash
docker build -t invoicex .
docker run --rm -p 8000:8000 --env-file .env invoicex
```

| Status | When |
| --- | --- |
| 200 | extracted (check `needs_review`) |
| 413 | file over the size limit |
| 415 | not a PDF, PNG, JPEG, GIF or WebP |
| 422 | no file in the request, or the model declined to process the document |
| 502 | the Anthropic API returned an error, or the output didn't match the schema |
| 503 | rate-limited after the SDK's retries |

### Input limits

File type is detected from the first bytes of the file, not the name or upload header.
The API caps a request at 32 MB, and base64 encoding makes the file about a third larger,
so files over 22 MB are rejected before any API call. The HTTP API stops reading an upload once
it is past the limit instead of storing it first. Page-count and image-dimension
limits are left to the API, whose error message is passed through.

## Output schema

Every extraction returns this envelope. The `invoice` below is the ground-truth file
`samples/invoice_13.json`, shown to illustrate the shape. It is not a captured model
response.

```json
{
  "source": "samples/invoice_13.pdf",
  "model": "claude-opus-5-5",
  "invoice": {
    "vendor_name": "Atelier Mirabeau SARL",
    "vendor_address": "8 rue des Lilas, 69003 Lyon, France",
    "invoice_number": "26/7997",
    "invoice_date": "2026-06-20",
    "due_date": "2026-08-04",
    "currency": "EUR",
    "bill_to_name": "Okafor & Lindqvist Architects",
    "line_items": [
      {
        "description": "Printed brochures (box of 250)",
        "quantity": "4",
        "unit_price": "136.00",
        "amount": "544.00"
      },
      {
        "description": "Data pipeline setup",
        "quantity": "3",
        "unit_price": "3079.66",
        "amount": "9238.98"
      },
      {
        "description": "Brand identity workshop",
        "quantity": "2",
        "unit_price": "1726.04",
        "amount": "3452.08"
      }
    ],
    "subtotal": "13235.06",
    "tax": "2647.01",
    "total": "15882.07"
  },
  "warnings": [],
  "needs_review": false
}
```

Money is serialised as a string so the exact decimal survives JSON. Any field can be
`null` when it isn't printed on the document. Discounts are line items with a negative
`amount`.

## Validation rules

Each failed rule adds a warning, and any warning sets `needs_review: true`. Nothing is
dropped: the extracted values are returned either way.

| Rule | Example warning |
| --- | --- |
| vendor name, invoice number, invoice date and total are present | `missing total` |
| currency is present and a real ISO 4217 code | `unknown currency code '$'` |
| at least one line item | `no line items` |
| every line has an amount | `line 2: no amount` |
| a line without a quantity has the same unit price and amount | `line 2: no quantity, but unit_price is 33.33 and amount is 99.99` |
| quantity × unit price ≈ amount, where all three are printed | `line 2: quantity x unit_price = 99.99 but amount is 109.99` |
| line items sum ≈ subtotal | `line items sum to 949.99 but subtotal is 900.00` |
| subtotal + tax ≈ total (line sum stands in for a missing subtotal) | `subtotal + tax = 1139.99 but total is 1200.00` |
| tax is 0% to 30% of the subtotal (or line sum) | `tax 300.00 is 31.6% of the subtotal 949.99; expected 0% to 30%` |
| invoice date is not after tomorrow, nor more than 10 years ago | `invoice date 2062-03-04 is in the future` |
| due date is on or after invoice date, and at most a year later | `due date 2026-03-01 is before invoice date 2026-03-04` |
| dates and amounts can be parsed | `due_date: could not read date 'soon'` |
| a date with slashes or dashes can only be read one way | `invoice_date: '04/03/2026' was read as 2026-03-04 but could be 2026-04-03` |
| no earlier invoice in the batch, or in a `--known` one, has the same vendor, number and total | `possible duplicate of samples/a.pdf: same vendor, invoice number and total` |

"≈" means within 0.02 in the invoice currency, with two allowances for rounding that
would otherwise trip the check on long or high-quantity invoices:

- a unit price printed to the cent can be up to half a cent off the real price, so the
  line check also allows half a unit of the price's last decimal place per unit
  (1000 × 0.33 against an amount of 333.33 passes; 1000 × 0.330 does not)
- a subtotal computed before each line was rounded can be off by half a cent per line,
  so the subtotal check allows the larger of 0.02 and 0.005 per line

The tax-rate ceiling catches a subtotal or total read into the tax field. It is not a
check against the vendor's actual rate: the schema has no tax rate or country. Standard
VAT, GST and sales-tax rates sit below 30% almost everywhere; an invoice with a genuine
higher rate gets flagged for review. Credit notes, where subtotal and tax are both
negative, pass the same check. `validate_invoice` takes `tolerance` and `max_tax_rate`
arguments for callers that need different limits, and `today` for a run over old invoices.

The duplicate check runs in `extract DIR` and `batch`, not on single files or the HTTP
API. Vendor name and invoice number are compared after case-folding and dropping spaces
and punctuation, so `INV-0042` and `inv 0042` match; the total must be equal. Invoices
missing any of the three are not compared. The first copy passes and each later copy is
flagged with the file it repeats, which is the usual accounts-payable rule and lets rows
be written as each file finishes.

`--known` adds the results of earlier batches to the comparison, read from their JSONL files
(repeat it for more than one). The reason then names both the invoice and the file it was
found in: `possible duplicate of november/a.pdf in november.jsonl: same vendor, invoice number
and total`.

### What the rules catch

`scripts/measure_checks.py` takes the 18 sample invoices, puts one mistake at a time into the
correct values, and counts how many end in a review. Every place a mistake fits is tried
once. No model is involved, so this says what happens to a mistake, not how often one is
made. The rules are told that today is 15 November 2026, 30 days after the newest sample.
None of the 18 correct invoices is flagged.

```bash
python scripts/measure_checks.py samples/
```

| One mistake | Flagged | Tried | Share |
| --- | --- | --- | --- |
| amount: one digit misread | 1256 | 1313 | 95.7% |
| amount: one digit dropped | 1160 | 1183 | 98.1% |
| amount: two digits swapped | 729 | 729 | 100.0% |
| amount: decimal point lost | 208 | 208 | 100.0% |
| amount: missed (null) | 193 | 302 | 63.9% |
| subtotal, tax or total swapped | 49 | 49 | 100.0% |
| two columns of a line swapped | 74 | 157 | 47.1% |
| line missed | 84 | 84 | 100.0% |
| line read twice | 84 | 84 | 100.0% |
| date: one digit misread | 151 | 203 | 74.4% |
| date: day and month swapped | 5 | 11 | 45.5% |
| wrong kind of dollar | 0 | 6 | 0.0% |
| vendor and customer swapped | 0 | 18 | 0.0% |
| invoice number: digit misread | 0 | 102 | 0.0% |

So an `ok` status says a lot about the amounts, something about the dates and little else.
The 57 misread digits that get through are all in the cents, inside the rounding allowances.
A missed amount gets through if it is a unit price, a quantity of one or a subtotal, which
plenty of invoices don't print. Quantity and unit price can trade places unseen because their
product stays the same. A date that is a few days or months off still looks like a date. Names,
invoice numbers and the choice between dollars have nothing on the page to be checked against.

## Evaluation

`scripts/make_samples.py` renders 18 fictional invoices with reportlab and writes a
ground-truth JSON next to each. Three of them are also rendered to greyscale PNG to
exercise the image path. The set covers:

- three layouts with different labels ("Invoice No." / "Invoice #", "Total" / "Amount due" / "Balance due")
- nine currencies, including JPY with no minor unit and `$` used for USD, CAD and AUD
- date formats `2026-03-04`, `04/03/2026`, `04.03.2026`, `March 4, 2026`, `4 March 2026`, `04-Mar-2026`
- number formats `1,234.56`, `1.234,56`, `1 234,56`, `1'234.56`
- 1 to 12 line items, a discount line, and invoices with no tax line, no due date and no subtotal

The generator is seeded and reportlab runs in invariant mode, so regenerating gives
identical files; a test checks that the committed ground truth matches the generator.

`invoicex eval` compares each field to the ground truth:

- strings: equal after case-folding and collapsing punctuation and whitespace
- dates and currency: exact
- money and quantities: within 0.01
- line items: each ground-truth line is paired with its best-matching predicted line
  (description similarity plus matching numbers), then compared field by field; unmatched
  lines count as wrong, and `line_items.count` checks the number of lines
- a document whose extraction failed counts every field as wrong

It prints correct / total / accuracy per field and an overall figure. I haven't included
accuracy numbers here because they only mean something from a real API run; run
`invoicex eval samples/` with your own key. To see the report format offline,
`examples/handmade_predictions.jsonl` holds hand-edited predictions with deliberate mistakes:

```bash
invoicex eval samples/ --predictions examples/handmade_predictions.jsonl --show-mismatches
```

## Design decisions

**Claude reads the PDF directly instead of OCR plus rules.** The usual alternative is OCR
into text, then regexes or per-vendor templates. Templates break whenever a vendor changes
its layout, and OCR text loses the table structure that tells you which number is the unit
price. Claude takes the PDF (text and page images) or a scan in the same request, so one
code path covers every layout here. The cost is per-document API spend, a few seconds of
latency, non-deterministic output, and the document leaving your infrastructure. For a
small, fixed set of high-volume vendors, templates would be cheaper and just as accurate.

**Structured outputs with a small, hand-written schema.** The API constrains the reply to
the JSON schema, so there is no "find the JSON in the text" parsing. Every value in that
schema is a nullable string, which keeps money away from floats and keeps format handling
in one place in Python. The schema is written by hand rather than generated from the
Pydantic model so the wire format stays minimal; a test checks the two agree. The response
is still validated with Pydantic in case the API or SDK behaves differently than expected.

**The model normalises formats, Python checks them.** The prompt asks for ISO dates and
plain decimals because the model can see that a vendor is in the UK and read `04/03/2026`
as 4 March; a parser in Python can't. The Python parsers accept common variants anyway,
in case the model echoes the printed format, and anything they can't read becomes a
warning. So does a date like `04/03/2026` if the model does echo it: the parser takes the day
first and says what the other reading would be. An amount field holding more than one number
(`1,234.56 (2 items)`) counts as unreadable: picking one would hide the problem. The same goes
for a number that is only part of the value: `19%`, `1½`, `1.5 million`, or `100.00 CR`, which
is a credit in some places and ten million in others.

The parsers have property-based tests (Hypothesis) as well as examples. They generate
amounts and dates, print them the ways invoices do (eight number layouts, currency marks
before and after, eight ways of writing a negative, padded and unpadded dates, ordinals,
upper and lower case) and check that the value reads back exactly; on arbitrary text they
check that the only failure is a `ValueError`, which becomes a warning. They caught three
bugs in the amount parser, now fixed: a currency mark ending in a dot (`Rs. 450.00`) read
as 45000, a minus after the symbol (`$-50.00`) was dropped, and `0,125` or `1234,567` was
read as thousands.

**Validate in code instead of trusting the model.** A misread amount rarely survives the
arithmetic, because the numbers on an invoice are redundant: the rules flag 95.7% of single
misread digits in the samples ([full table](#what-the-rules-catch)). The prompt tells the model not to calculate values that aren't
printed, so the subtotal and total it returns are independent readings and the cross-checks
mean something. All arithmetic uses `Decimal`.

**`needs_review` instead of hard failures.** In an accounts-payable queue, an invoice with
one doubtful field is still mostly done; a person fixes the flagged field rather than
keying the whole document. Hard errors are kept for cases where there is nothing to
return: unreadable input, API errors, refusals, or output that doesn't match the schema.

**One module talks to the API.** `llm.py` builds the request, maps SDK exceptions to
`LLMError` with the upstream status code, and checks `stop_reason` before reading content
(`refusal` and `max_tokens` become errors). Tests pass a fake client, so the suite and CI
never touch the network. The SDK already retries rate limits and 5xx responses, so there is
no retry loop here. Requests opt into the API's server-side refusal fallback; the result
records which model actually answered.

**Batch runs isolate failures.** Each file is wrapped in its own try block and written to
the output as soon as it finishes, so a rate limit or an odd file costs one row, not the run.
An error that has nothing to do with the file, such as a rejected key or a model that doesn't
exist, stops the run at once: sending the rest would only get the same answer.

## Limitations and next steps

- No accuracy figures yet. The synthetic samples are cleaner than real invoices (no skewed
  scans, stamps, handwriting or multi-page tables), so expect real-world numbers to be
  lower. A labelled set of real, anonymised invoices is the next step.
- Batches run one file at a time. For volume, the Message Batches API is cheaper and
  asynchronous, though it doesn't accept the refusal-fallback parameter.
- The schema is deliberately small: no per-line tax, multiple tax rates, PO numbers,
  payment terms or bank details.
- Line-item alignment in the evaluator is greedy, not an optimal assignment. With the line
  counts on invoices this gives the same pairs in practice.
- Tolerances are absolute amounts in the invoice currency, not scaled to its minor
  unit, so 0.02 is effectively exact for JPY. The rounding allowances assume prices
  printed to at least the cent.
- The tax check only bounds the overall rate. With no per-line tax or tax rate in the
  schema, an invoice that mixes rates can't be checked line by line, and a genuine rate
  above 30% is flagged.
- A bare `$` or `¥` is not mapped to a currency; it fails the currency check so a person
  decides.
- `1.234` is read as 1.234 and `1,234` as 1234; there is no way to tell from the string
  alone. The prompt asks the model for plain decimals, so this only
  matters when it echoes the printed format.
- Duplicate detection sees the current batch and the result files given with `--known`. There
  is no store of invoices already received or paid, so a repeat from a batch that isn't named
  is not caught, and neither is one whose vendor, number or total was read differently.
- The API has no authentication or rate limiting; it is meant to sit behind a gateway.

## Project layout

```
src/invoicex/       package (CLI entry point: invoicex)
scripts/            make_samples.py, the synthetic data generator; measure_checks.py
samples/            generated PDFs, PNGs and ground-truth JSON
examples/           hand-edited predictions for trying the evaluator offline
tests/              pytest suite with a fake Anthropic client and Hypothesis property tests
```

## License

MIT

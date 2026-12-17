"""Render fictional invoices to PDF, with a ground-truth JSON file next to each.

    python scripts/make_samples.py --out samples

Output is deterministic for a given --seed (reportlab's invariant mode pins the
timestamps and document IDs), so regenerating the committed samples gives no diff.
"""

import argparse
import random
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab import rl_config
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, LETTER
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from invoicex.schema import Invoice, LineItem

rl_config.invariant = 1

DEFAULT_SEED = 2026
DEFAULT_COUNT = 18
PNG_SAMPLES = (2, 7, 12)  # rendered as PNG too, one per layout

# Specific indexes get the awkward cases so every run of the generator covers them.
DISCOUNT_SAMPLE = 4
NO_TAX_SAMPLE = 6
NO_DUE_DATE_SAMPLE = 9
NO_SUBTOTAL_SAMPLE = 11
LONG_SAMPLE = 13


@dataclass(frozen=True)
class Vendor:
    name: str
    address: tuple[str, ...]
    currency: str
    symbol: str
    tax_label: str
    tax_rate: str
    date_style: str
    number_style: str


# fmt: off
VENDORS = [
    Vendor("Harborline Analytics LLC", ("410 Harbor Ave, Suite 12", "Portland, OR 97204", "USA"),
           "USD", "$", "Sales tax", "0.0825", "us", "en"),
    Vendor("Quillfeather Design Ltd", ("14 Wharf Road", "Bristol BS1 4QA", "United Kingdom"),
           "GBP", "£", "VAT", "0.20", "uk", "en"),
    Vendor("Kessler & Brandt GmbH", ("Lindenstraße 42", "10969 Berlin", "Germany"),
           "EUR", "€", "MwSt.", "0.19", "de", "de"),
    Vendor("Atelier Mirabeau SARL", ("8 rue des Lilas", "69003 Lyon", "France"),
           "EUR", "€", "TVA", "0.20", "uk", "fr"),
    Vendor("Maple Ridge Supply Co.", ("2200 Rue Sainte-Catherine O", "Montréal, QC H3H 1M1",
           "Canada"), "CAD", "$", "HST", "0.13", "iso", "en"),
    Vendor("Southern Cross Freight Pty Ltd", ("Level 3, 88 George St", "Sydney NSW 2000",
           "Australia"), "AUD", "$", "GST", "0.10", "long", "en"),
    Vendor("Hoshizora Instruments KK", ("2-4-1 Shibakoen", "Minato-ku, Tokyo 105-0011", "Japan"),
           "JPY", "¥", "Consumption tax", "0.10", "iso", "en"),
    Vendor("Alpenglow Advisory AG", ("Bahnhofstrasse 21", "8001 Zürich", "Switzerland"),
           "CHF", "CHF", "MWST", "0.081", "de", "ch"),
    Vendor("Lotus Grid Technologies Pvt Ltd", ("5th Floor, Cauvery Tower", "Bengaluru 560001",
           "India"), "INR", "Rs.", "GST", "0.18", "in", "en"),
]

CUSTOMERS = [
    "Brightwater Dental Group", "Okafor & Lindqvist Architects", "Tidewell Coffee Roasters",
    "Meridian Field Services", "Copperleaf Hotels", "Nordvik Marine AS",
    "Sunfold Solar Cooperative", "Pinecrest Veterinary Clinic", "Halvorsen Print Works",
]

# (description, min price, max price) in USD-ish units; scaled for JPY and INR.
CATALOG = [
    ("Consulting hours", 80, 220), ("Website maintenance (monthly)", 150, 600),
    ("Data pipeline setup", 900, 4000), ("Cloud hosting - standard plan", 40, 300),
    ("Brand identity workshop", 500, 2500), ("Printed brochures (box of 250)", 60, 180),
    ("Shipping and handling", 15, 90), ("Ergonomic office chair", 180, 450),
    ("USB-C docking station", 90, 260), ("Annual software licence", 200, 1500),
    ("On-site training day", 700, 1800), ("Replacement filter cartridge", 12, 45),
    ("Technical support retainer", 300, 1200), ("Copywriting (per article)", 120, 400),
]

LAYOUT_LABELS = {
    0: (["Description", "Qty", "Unit Price", "Amount"], ("Subtotal", "{tax} ({rate}%)", "Total")),
    1: (["Item", "Qty", "Rate", "Line total"],
        ("Net amount", "{tax} {rate}%", "Amount due ({code})")),
    2: (["#", "Description", "Quantity", "Price", "Total"], ("Subtotal", "Tax", "Balance due")),
}

BAND_STYLE = [
    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#1f4e79")),
    ("TEXTCOLOR", (0, 0), (-1, -1), colors.white), ("FONTNAME", (0, 0), (-1, -1), "Helvetica-Bold"),
    ("FONTSIZE", (0, 0), (-1, -1), 14), ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
]
TOTALS_STYLE = [("ALIGN", (1, 0), (1, -1), "RIGHT"),
                ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold")]
ITEM_RULES = {
    0: ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
    1: ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.whitesmoke]),
    2: ("LINEBELOW", (0, 0), (-1, 0), 0.8, colors.black),
}
# fmt: on

PRICE_SCALE = {"JPY": 150, "INR": 80}


def money(value: Decimal, currency: str) -> Decimal:
    places = Decimal("1") if currency == "JPY" else Decimal("0.01")
    return value.quantize(places, rounding=ROUND_HALF_UP)


def format_number(value: Decimal, style: str, places: int) -> str:
    text = f"{value:,.{places}f}"
    if style == "de":
        return text.replace(",", "_").replace(".", ",").replace("_", ".")
    if style == "fr":
        return text.replace(",", " ").replace(".", ",")
    if style == "ch":
        return text.replace(",", "'")
    return text


def format_date(d: date, style: str) -> str:
    formats = {
        "us": f"{d:%B} {d.day}, {d.year}",
        "uk": f"{d:%d/%m/%Y}",
        "de": f"{d:%d.%m.%Y}",
        "long": f"{d.day} {d:%B %Y}",
        "in": f"{d:%d-%b-%Y}",
    }
    return formats.get(style, d.isoformat())


def make_invoice(rng: random.Random, index: int) -> tuple[Invoice, Vendor, str]:
    vendor = VENDORS[index % len(VENDORS)]
    currency = vendor.currency
    scale = PRICE_SCALE.get(currency, 1)

    if index == NO_SUBTOTAL_SAMPLE:
        n_items = 1
    elif index == LONG_SAMPLE:
        n_items = 12
    else:
        n_items = rng.randint(1, 8)

    items = []
    for description, low, high in rng.sample(CATALOG, n_items):
        price = money(Decimal(rng.randint(low * 100, high * 100) * scale) / 100, currency)
        if description.startswith("Consulting"):
            quantity = Decimal(rng.randint(2, 16)) / 2  # half-hour steps
        else:
            quantity = Decimal(rng.randint(1, 6))
        amount = money(quantity * price, currency)
        items.append(
            LineItem(description=description, quantity=quantity, unit_price=price, amount=amount)
        )

    if index == DISCOUNT_SAMPLE:
        gross = sum((item.amount for item in items), Decimal(0))
        items.append(
            LineItem(description="Loyalty discount (10%)", amount=-money(gross / 10, currency))
        )

    subtotal = sum((item.amount for item in items), Decimal(0))
    tax = None
    if index != NO_TAX_SAMPLE:
        tax = money(subtotal * Decimal(vendor.tax_rate), currency)
    issued = date(2026, 1, 5) + timedelta(days=rng.randint(0, 300))
    due = None
    if index != NO_DUE_DATE_SAMPLE:
        due = issued + timedelta(days=rng.choice([14, 30, 45]))
    number = rng.randint(100, 9999)
    numbering = [f"INV-2026-{number:04d}", f"{number:05d}", f"RE-{number}", f"26/{number:04d}"]

    invoice = Invoice(
        vendor_name=vendor.name,
        vendor_address=", ".join(vendor.address),
        invoice_number=rng.choice(numbering),
        invoice_date=issued,
        due_date=due,
        currency=currency,
        bill_to_name=rng.choice(CUSTOMERS),
        line_items=items,
        subtotal=None if index == NO_SUBTOTAL_SAMPLE else subtotal,
        tax=tax,
        total=subtotal + (tax or 0),
    )
    customer_address = f"{rng.randint(1, 250)} {rng.choice(['Mill', 'Station', 'Park'])} Street"
    return invoice, vendor, customer_address


def render_pdf(
    path: Path, invoice: Invoice, vendor: Vendor, customer_address: str, layout: int
) -> None:
    styles = getSampleStyleSheet()
    normal = styles["Normal"]
    small = ParagraphStyle("small", parent=normal, fontSize=8, textColor=colors.grey)
    places = 0 if vendor.currency == "JPY" else 2

    def num(value: Decimal) -> str:
        return format_number(value, vendor.number_style, places)

    def with_currency(value: Decimal) -> str:
        if layout == 1:
            return f"{vendor.currency} {num(value)}"
        if layout == 2:
            return num(value)  # this layout states the currency once, above the table
        if vendor.number_style in ("de", "fr"):
            return f"{num(value)} {vendor.symbol}"
        separator = "" if len(vendor.symbol) == 1 else " "
        return f"{vendor.symbol}{separator}{num(value)}"

    issued = format_date(invoice.invoice_date, vendor.date_style)
    due = format_date(invoice.due_date, vendor.date_style) if invoice.due_date else "On receipt"
    rate = f"{Decimal(vendor.tax_rate) * 100:.2f}".rstrip("0").rstrip(".")
    header, total_labels = LAYOUT_LABELS[layout]
    total_labels = [
        label.format(tax=vendor.tax_label, rate=rate, code=vendor.currency)
        for label in total_labels
    ]

    rows = []
    for n, item in enumerate(invoice.line_items, start=1):
        qty = ""
        if item.quantity is not None:
            qty = f"{item.quantity:f}"
            if vendor.number_style in ("de", "fr"):
                qty = qty.replace(".", ",")
        price = num(item.unit_price) if item.unit_price is not None else ""
        row = [item.description, qty, price, num(item.amount)]
        rows.append([str(n), *row] if layout == 2 else row)

    totals = []
    if invoice.subtotal is not None:
        totals.append([total_labels[0], with_currency(invoice.subtotal)])
    if invoice.tax is not None:
        totals.append([total_labels[1], with_currency(invoice.tax)])
    totals.append([total_labels[2], with_currency(invoice.total)])

    vendor_block = f"<b>{escape(vendor.name)}</b><br/>" + "<br/>".join(vendor.address)
    customer = escape(invoice.bill_to_name)
    story: list = []
    if layout == 0:
        title = Paragraph("<font size=22><b>INVOICE</b></font>", normal)
        story.append(
            Table([[Paragraph(vendor_block, normal), title]], colWidths=[110 * mm, 60 * mm])
        )
        meta = [["Invoice No.", invoice.invoice_number], ["Date", issued], ["Due Date", due]]
        story += [Spacer(1, 6 * mm), Table(meta, hAlign="RIGHT"), Spacer(1, 6 * mm)]
        story.append(Paragraph(f"<b>Bill To:</b><br/>{customer}<br/>{customer_address}", normal))
    elif layout == 1:
        band = Table([[vendor.name, "TAX INVOICE"]], colWidths=[120 * mm, 50 * mm])
        band.setStyle(TableStyle(BAND_STYLE))
        story += [band, Paragraph(" / ".join(vendor.address), small), Spacer(1, 6 * mm)]
        info = [
            ["Billed to", "Invoice #", invoice.invoice_number],
            [invoice.bill_to_name, "Issued", issued],
            [customer_address, "Payment due", due],
        ]
        story.append(Table(info, colWidths=[90 * mm, 35 * mm, 45 * mm]))
    else:
        story += [Paragraph(vendor_block, normal), Spacer(1, 8 * mm)]
        story.append(Paragraph("Invoice", styles["Heading1"]))
        story.append(Paragraph(f"Invoice number: {invoice.invoice_number}", normal))
        story.append(Paragraph(f"Invoice date: {issued}", normal))
        story.append(Paragraph(f"Due: {due}", normal))
        story.append(Paragraph(f"Customer: {customer}", normal))
        story.append(Paragraph(f"All amounts in {vendor.currency}.", small))

    numeric_from = 2 if layout == 2 else 1
    items_table = Table([header, *rows], hAlign="LEFT", repeatRows=1)
    items_table.setStyle(
        TableStyle(
            [
                ("ALIGN", (numeric_from, 0), (-1, -1), "RIGHT"),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ITEM_RULES[layout],
            ]
        )
    )
    summary = Table(totals, hAlign="RIGHT")
    summary.setStyle(TableStyle(TOTALS_STYLE))
    footer = "Synthetic sample for testing. All names, addresses and figures are fictional."
    story += [Spacer(1, 8 * mm), items_table, Spacer(1, 4 * mm), summary]
    story += [Spacer(1, 12 * mm), Paragraph(footer, small)]

    pagesize = LETTER if vendor.currency in ("USD", "CAD") else A4
    title = f"Invoice {invoice.invoice_number}"
    SimpleDocTemplate(str(path), pagesize=pagesize, title=title).build(story)


def render_png(pdf_path: Path, png_path: Path) -> None:
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(str(pdf_path))
    try:
        # Greyscale at ~110 dpi looks like an office scan and keeps the file small.
        image = pdf[0].render(scale=1.5).to_pil().convert("L")
        image.save(png_path, optimize=True)
    finally:
        pdf.close()


def generate(
    out_dir: Path,
    count: int = DEFAULT_COUNT,
    seed: int = DEFAULT_SEED,
    png_samples: tuple[int, ...] = PNG_SAMPLES,
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    written = []
    for index in range(count):
        invoice, vendor, customer_address = make_invoice(rng, index)
        stem = out_dir / f"invoice_{index + 1:02d}"
        render_pdf(stem.with_suffix(".pdf"), invoice, vendor, customer_address, layout=index % 3)
        stem.with_suffix(".json").write_text(
            invoice.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        written.append(stem.with_suffix(".pdf"))
        if index in png_samples:
            render_png(stem.with_suffix(".pdf"), stem.with_suffix(".png"))
            written.append(stem.with_suffix(".png"))
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description="Render synthetic invoice samples.")
    parser.add_argument("--out", type=Path, default=Path("samples"))
    parser.add_argument("--count", type=int, default=DEFAULT_COUNT)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--no-png", action="store_true", help="skip PNG rendering")
    args = parser.parse_args()
    written = generate(args.out, args.count, args.seed, () if args.no_png else PNG_SAMPLES)
    print(f"wrote {len(written)} documents and {args.count} ground-truth files to {args.out}")


if __name__ == "__main__":
    main()

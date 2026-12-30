"""Turn the model's string output into typed values.

The prompt asks for ISO dates and plain decimals, and the model usually complies.
When it echoes the document's own formatting instead, these parsers accept the
common variants. Anything they can't read becomes a warning, not an exception.
"""

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from invoicex.schema import Invoice, LineItem, RawInvoice

# Active ISO 4217 codes (2025), including XCG and ZWG which replaced ANG and ZWL.
_ISO_4217 = """
    AED AFN ALL AMD AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD
    BTN BWP BYN BZD CAD CDF CHF CLP CNY COP CRC CUP CVE CZK DJF DKK DOP DZD EGP ERN
    ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD HNL HTG HUF IDR ILS INR IQD
    IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD KZT LAK LBP LKR LRD LSL LYD
    MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK NPR NZD
    OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD RUB RWF SAR SBD SCR SDG SEK SGD SHP
    SLE SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX USD
    UYU UZS VES VND VUV WST XAF XCD XCG XOF XPF YER ZAR ZMW ZWG
"""
ISO_4217_CODES = frozenset(_ISO_4217.split())

# Only symbols that point at a single currency. A bare "$" or "¥" is left alone so it
# fails the currency check and gets a human look instead of a silent guess.
CURRENCY_SYMBOLS = {
    "US$": "USD",
    "C$": "CAD",
    "CA$": "CAD",
    "A$": "AUD",
    "AU$": "AUD",
    "€": "EUR",
    "£": "GBP",
    "₹": "INR",
}

# Day-first is tried before month-first. This is only a fallback: the prompt asks for
# ISO dates because the model can use the vendor's country to resolve 04/03 correctly.
DATE_FORMATS = (
    "%d/%m/%Y",
    "%m/%d/%Y",
    "%d.%m.%Y",
    "%d-%m-%Y",
    "%B %d, %Y",
    "%b %d, %Y",
    "%d %B %Y",
    "%d %b %Y",
    "%d-%b-%Y",
)

# 04/03/2026 or 04-03-2026: either number could be the month. Dots are day-first everywhere.
_DAY_OR_MONTH_FIRST = re.compile(r"(\d{1,2})([/-])(\d{1,2})\2(\d{4})")

_ORDINAL_SUFFIX = re.compile(r"(\d)(st|nd|rd|th)\b", re.IGNORECASE)


def parse_date(value: str | None) -> date | None:
    if value is None or not value.strip():
        return None
    text = " ".join(_ORDINAL_SUFFIX.sub(r"\1", value).split())
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        pass
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"unrecognised date: {value!r}")


def other_reading(value: str) -> date | None:
    """The date with day and month the other way round, if `value` can be read both ways."""
    match = _DAY_OR_MONTH_FIRST.fullmatch(value.strip())
    if match is None:
        return None
    first, second, year = int(match[1]), int(match[3]), int(match[4])
    if first == second or not (1 <= first <= 12 and 1 <= second <= 12 and year):
        return None
    return date(year, first, second)


def parse_amount(value: str | int | float | Decimal | None) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int | float):
        return Decimal(str(value))

    text = _MINUS.sub("-", value.strip())
    if not text:
        return None
    matches = list(_NUMBER.finditer(text))
    if not matches:
        raise ValueError(f"no digits in amount: {value!r}")
    if len(matches) > 1:
        raise ValueError(f"more than one number in amount: {value!r}")
    match = matches[0]
    before, after = text[: match.start()], text[match.end() :]
    if _NOT_THE_WHOLE_VALUE.match(after):
        raise ValueError(f"the number is not the whole amount: {value!r}")
    # The sign can sit before or after a currency mark: -$5, $-5, USD -5, ($5), 5-. A dash
    # after a decimal mark stands for zero cents instead: "50,-", "CHF 50.-".
    minus_after = after.rstrip().endswith("-") and not re.match(r"\s*[.,]\s*-", after)
    negative = "-" in before or minus_after or ("(" in before and ")" in after)
    try:
        number = Decimal(_strip_grouping(match.group()))
    except (ValueError, InvalidOperation) as exc:
        raise ValueError(f"unrecognised amount: {value!r}") from exc
    return -number if negative else number


# Dashes printed as a minus sign: hyphens, figure dash, en dash and the real minus. The em
# dash is left out because it is mostly used to separate text.
_MINUS = re.compile("[\u2010-\u2013\u2212\uff0d]")

# What can follow a number and change what it stands for: a percent sign (a tax rate in the
# tax field), a fraction ("1½"), or a word for thousands or millions. "Cr" is a credit in
# one country and ten million in another. A plain "m" is left out: it is mostly metres.
_NOT_THE_WHOLE_VALUE = re.compile(
    r"\s*(?:[%‰\u066a\u00bc-\u00be\u2150-\u215f]"
    r"|(?:k|cr|crores?|lakhs?|lacs?|thousand|million|billion|mn|mio|bn)\b)",
    re.IGNORECASE,
)

# One number: digits with any grouping marks between them, plus a leading decimal point
# (".50") unless it ends a word, as in "Rs.450" or "Fr. 1'234.50".
_NUMBER = re.compile(r"(?:(?<![^\W\d_])[.,])?\d(?:[\d.,'’\s]*\d)?")

# A leading thousands group: one to three digits, not starting with zero.
_LEADING_GROUP = re.compile(r"[1-9]\d{0,2}")

# Grouped digits: the same mark throughout and three digits in the last group. The groups
# in between can have two, for Indian grouping ("12,34,567").
_GROUPED = re.compile(r"[1-9]\d{0,2}([., ])(?:\d{2,3}\1)*\d{3}")


def _strip_grouping(digits: str) -> str:
    """Remove thousands separators and make '.' the decimal point.

    If both '.' and ',' appear, whichever comes last is the decimal separator. A lone
    comma followed by exactly three digits is read as grouping ("1,234") when what comes
    before it could be a leading group, otherwise as a decimal comma ("12,50", "0,125",
    "1234,567"). A lone dot is always a decimal point.

    Raises ValueError if what is left doesn't look like grouping, which usually means two
    numbers in one field ("100.00 200.00").
    """
    digits = re.sub(r"\s*([.,])\s*", r"\1", digits)  # "1 234, 56"
    digits = re.sub(r"['’\s]+", " ", digits)
    last_dot, last_comma = digits.rfind("."), digits.rfind(",")
    if last_dot >= 0 and last_comma >= 0:
        decimal_sep = "." if last_dot > last_comma else ","
    elif last_comma >= 0:
        whole, fraction = digits[:last_comma], digits[last_comma + 1 :]
        is_grouping = len(fraction) == 3 and bool(_LEADING_GROUP.fullmatch(whole))
        is_decimal = digits.count(",") == 1 and not is_grouping
        decimal_sep = "," if is_decimal else None
    elif digits.count(".") == 1:
        decimal_sep = "."
    else:
        decimal_sep = None

    whole, point, fraction = digits.rpartition(decimal_sep) if decimal_sep else (digits, "", "")
    if " " in fraction or not (_GROUPED.fullmatch(whole) or re.fullmatch(r"\d*", whole)):
        raise ValueError(f"not a single number: {digits!r}")
    return re.sub(r"[., ]", "", whole) + ("." if point else "") + fraction


def normalize_currency(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    text = value.strip().upper()
    return CURRENCY_SYMBOLS.get(text, text)


def clean_text(value: str | None) -> str | None:
    if value is None:
        return None
    lines = (" ".join(line.split()) for line in value.splitlines())
    joined = ", ".join(line for line in lines if line)
    return joined or None


def normalize_invoice(raw: RawInvoice) -> tuple[Invoice, list[str]]:
    warnings: list[str] = []

    def amount(label: str, value: str | None) -> Decimal | None:
        try:
            return parse_amount(value)
        except ValueError:
            warnings.append(f"{label}: could not read amount {value!r}")
            return None

    def day(label: str, value: str | None) -> date | None:
        try:
            parsed = parse_date(value)
        except ValueError:
            warnings.append(f"{label}: could not read date {value!r}")
            return None
        if value is not None and (other := other_reading(value)):
            warnings.append(f"{label}: {value!r} was read as {parsed} but could be {other}")
        return parsed

    items = [
        LineItem(
            description=clean_text(item.description),
            quantity=amount(f"line {n} quantity", item.quantity),
            unit_price=amount(f"line {n} unit_price", item.unit_price),
            amount=amount(f"line {n} amount", item.amount),
        )
        for n, item in enumerate(raw.line_items, start=1)
    ]
    invoice = Invoice(
        vendor_name=clean_text(raw.vendor_name),
        vendor_address=clean_text(raw.vendor_address),
        invoice_number=clean_text(raw.invoice_number),
        invoice_date=day("invoice_date", raw.invoice_date),
        due_date=day("due_date", raw.due_date),
        currency=normalize_currency(raw.currency),
        bill_to_name=clean_text(raw.bill_to_name),
        line_items=items,
        subtotal=amount("subtotal", raw.subtotal),
        tax=amount("tax", raw.tax),
        total=amount("total", raw.total),
    )
    return invoice, warnings

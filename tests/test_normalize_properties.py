"""Property-based tests for the amount and date parsers.

Each test formats a generated value the way an invoice might print it and checks the
parser reads back the same value, or feeds it arbitrary text and checks it fails only
with ValueError. The example-based cases live in test_normalize.py.
"""

from collections.abc import Callable
from datetime import date
from decimal import Decimal

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from invoicex.normalize import parse_amount, parse_date

# Amounts in cents, up to a billion in the invoice currency.
cents = st.integers(min_value=0, max_value=100_000_000_000)


def group(whole: int, sep: str, indian: bool = False) -> str:
    digits = str(whole)
    if indian and len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        pairs = []
        while len(head) > 2:
            head, pair = head[:-2], head[-2:]
            pairs.insert(0, pair)
        return sep.join([head, *pairs, tail])
    parts = []
    while len(digits) > 3:
        digits, part = digits[:-3], digits[-3:]
        parts.insert(0, part)
    return sep.join([digits, *parts])


def styled(amount: int, style: str) -> str:
    """Format a non-negative number of cents in one of the layouts invoices use."""
    whole, fraction = divmod(amount, 100)
    match style:
        case "plain":
            return f"{whole}.{fraction:02d}"
        case "english":
            return f"{group(whole, ',')}.{fraction:02d}"
        case "german":
            return f"{group(whole, '.')},{fraction:02d}"
        case "french":
            return f"{group(whole, ' ')},{fraction:02d}"
        case "french_nbsp":
            return f"{group(whole, chr(0x202F))},{fraction:02d}"
        case "swiss":
            return f"{group(whole, chr(39))}.{fraction:02d}"
        case "swiss_typographic":
            return f"{group(whole, chr(0x2019))}.{fraction:02d}"
        case "indian":
            return f"{group(whole, ',', indian=True)}.{fraction:02d}"
    raise AssertionError(style)


STYLES = (
    "plain",
    "english",
    "german",
    "french",
    "french_nbsp",
    "swiss",
    "swiss_typographic",
    "indian",
)

# Currency marks as they appear before or after an amount, including abbreviations
# that end in a dot.
PREFIXES = ("", "$", "€", "£", "US$", "CHF ", "USD ", "Rs. ", "Fr. ", "¥", "R$ ")
SUFFIXES = ("", " €", " EUR", " zł", " kr", " Rs.", " CHF")


@given(cents, st.sampled_from(STYLES), st.sampled_from(PREFIXES), st.sampled_from(SUFFIXES))
@example(45000, "plain", "Rs. ", "")  # a dotted currency mark before the number
@example(123456, "english", "", " Rs.")  # and after it
def test_formatted_amounts_round_trip(amount: int, style: str, prefix: str, suffix: str) -> None:
    text = prefix + styled(amount, style) + suffix
    assert parse_amount(text) == Decimal(amount).scaleb(-2), text


@given(cents, cents, st.sampled_from(STYLES), st.sampled_from((" ", "  ", "\n")))
@example(10000, 20000, "plain", " ")
def test_two_amounts_are_never_read_as_one(first: int, second: int, style: str, gap: str) -> None:
    with pytest.raises(ValueError):
        parse_amount(styled(first, style) + gap + styled(second, style))


NEGATIVE_FORMS = (
    "-{p}{n}",
    "{p}-{n}",
    "{p} -{n}",
    "({p}{n})",
    "{p}({n})",
    "{p}{n}-",
    "−{p}{n}",
    "–{p}{n}",
)


@given(
    st.integers(min_value=1, max_value=100_000_000_000),
    st.sampled_from(STYLES),
    st.sampled_from(("", "$", "€", "USD ", "Rs. ")),
    st.sampled_from(NEGATIVE_FORMS),
)
@example(5000, "plain", "$", "{p}-{n}")
def test_negative_amounts_in_every_notation(
    amount: int, style: str, prefix: str, form: str
) -> None:
    text = form.format(p=prefix, n=styled(amount, style))
    assert parse_amount(text) == -Decimal(amount).scaleb(-2), text


@given(st.integers(min_value=0, max_value=10**12))
def test_whole_numbers_with_comma_grouping(whole: int) -> None:
    # Integers grouped with dots ("1.234") are read as decimals by design, so only
    # comma grouping and plain digits are unambiguous.
    assert parse_amount(group(whole, ",")) == whole
    assert parse_amount(str(whole)) == whole


@given(
    # Whole parts that can't be a leading thousands group: zero, or four digits and up.
    st.one_of(st.just(0), st.integers(min_value=1000, max_value=10**9)),
    st.integers(min_value=0, max_value=999),
)
@example(0, 125)  # 0,125 kg
@example(1234, 567)  # 1234,567
def test_decimal_comma_with_three_places(whole: int, thousandths: int) -> None:
    # "1,234" could be grouping, but "0,125" and "1234,567" can't: a leading group
    # has one to three digits and doesn't start with zero.
    text = f"{whole},{thousandths:03d}"
    assert parse_amount(text) == Decimal(f"{whole}.{thousandths:03d}"), text


@given(st.text())
@example("1,234.56 (2 items)")
@example("12,50 / 3")
def test_amount_parser_fails_only_with_value_error(text: str) -> None:
    try:
        result = parse_amount(text)
    except ValueError:
        return
    assert result is None or isinstance(result, Decimal)


@given(st.text(alphabet=" \t\n$€£()"))
def test_amount_without_digits_is_none_or_rejected(text: str) -> None:
    try:
        result = parse_amount(text)
    except ValueError:
        return
    assert result is None


dates = st.dates(min_value=date(1900, 1, 1), max_value=date(2099, 12, 31))

# Formats that read back unambiguously. Month-first is tested separately.
UNAMBIGUOUS_FORMATS = (
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d.%m.%Y",
    "%d-%m-%Y",
    "%B %d, %Y",
    "%b %d, %Y",
    "%d %B %Y",
    "%d %b %Y",
    "%d-%b-%Y",
)


def ordinal(day: int) -> str:
    suffix = "th" if 11 <= day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


@given(dates, st.sampled_from(UNAMBIGUOUS_FORMATS), st.sampled_from((str, str.upper, str.lower)))
def test_formatted_dates_round_trip(day: date, fmt: str, case: Callable[[str], str]) -> None:
    text = case(day.strftime(fmt))
    assert parse_date(text) == day, text


@given(dates, st.sampled_from(("{d}/{m}/{Y}", "{d}.{m}.{Y}", "{d}-{m}-{Y}", "{d} {B} {Y}")))
def test_unpadded_and_spaced_dates(day: date, layout: str) -> None:
    # Single-digit days and months, and stray whitespace around the parts.
    text = layout.format(d=day.day, m=day.month, Y=day.year, B=f"{day:%B}")
    assert parse_date(text) == day, text
    assert parse_date(f"  {text.replace(' ', '   ')}  ") == day, text


@given(dates, st.sampled_from(("{d} {B} {Y}", "{B} {d}, {Y}", "{d} {b} {Y}")))
def test_ordinal_days(day: date, layout: str) -> None:
    text = layout.format(d=ordinal(day.day), B=f"{day:%B}", b=f"{day:%b}", Y=day.year)
    assert parse_date(text) == day, text


@given(dates)
def test_month_first_when_day_first_is_impossible(day: date) -> None:
    # Day-first is tried first, so 04/03 reads as 4 March. Month-first text only reads
    # back correctly when it can't be a valid day-first date, or both readings agree.
    text = day.strftime("%m/%d/%Y")
    if day.day > 12 or day.day == day.month:
        assert parse_date(text) == day, text
    else:
        assert parse_date(text) == date(day.year, day.day, day.month), text


@given(st.text())
@example("31/02/2026")
@example("2026-13-01")
def test_date_parser_fails_only_with_value_error(text: str) -> None:
    try:
        result = parse_date(text)
    except ValueError:
        return
    assert result is None or isinstance(result, date)

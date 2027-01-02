"""Page-local verification for document@3. Never infer a missing field."""

import re
from array import array
from datetime import date
from unicodedata import normalize
from uuid import uuid4

from .purchase import ReviewRequired, validate_value

GUIDANCE = """For a text PDF copy one continuous passage from the cited physical page.
Keep every letter, digit, sign, separator and punctuation mark in the quote. A line
break may be a space. Never join separate columns or translate a quote. If a heading
repeats, include adjacent printed words so the whole passage occurs exactly once.
Use at most 200 characters. For each header amount or date cite just its own label
and one complete value, including any currency sign or minus. For issue_date use
the invoice date, never a due date. Normalize English or German month names to ISO.
A printed € supports EUR. A bare $ does not identify a currency. Omit ambiguous
facts. For text supply an empty bbox. For scans supply the actual rectangle."""


def layout(text):
    """Fold layout whitespace only. Map each search character to the original page."""
    chars = []
    offsets = array("I")
    space = None
    for pos, char in enumerate(text):
        if char.isspace():
            if space is None:
                space = pos
            continue
        if space is not None and chars and chars[-1] not in ":€£$" and char not in ":€£$":
            chars.append(" ")
            offsets.append(space)
        chars.append(char)
        offsets.append(pos)
        space = None
    return "".join(chars), offsets


class Page:
    def __init__(self, original):
        self.original = original
        self.view, self.offsets = layout(original)

    def locate(self, item):
        quote = normalize("NFC", item.quote.strip())
        if not 1 <= len(quote) <= 200:
            raise ReviewRequired("citation_length_invalid")
        needle, _ = layout(quote)
        # Count complete tokens, including overlapping matches. An occurrence
        # inside "Rechnungsnummer" cannot disqualify a unique "Rechnung".
        prefix = r"(?<![\w.+,−/\-])" if needle[0].isalnum() else ""
        suffix = r"(?![\w/\-]|[.,]\d)" if needle[-1].isalnum() else ""
        matches = re.finditer(prefix + "(?=" + re.escape(needle) + suffix + ")", self.view)
        first = next(matches, None)
        if first is None:
            raise ReviewRequired("citation_unverified")
        if next(matches, None) is not None:
            raise ReviewRequired("citation_ambiguous")
        start = first.start()
        a = self.offsets[start]
        b = self.offsets[start + len(needle) - 1] + 1
        left, right = self.original[max(0, a - 32) : a], self.original[b : b + 32]
        if (
            b - a > 512
            or (
                re.match(r"(?:[€$£]|[A-Z]{3})?\s*\d", quote)
                and re.search(r"[+−(\-]\s*(?:[€$£]|[A-Z]{3})?\s*\Z|\d[ \u00a0\u202f]+\Z", left)
            )
            or (
                quote[-1].isdigit()
                and re.match(r"[ \u00a0\u202f]*(?:[.,]\d|[−)\-]|\d{3}\b)", right)
            )
        ):
            raise ReviewRequired("citation_unverified")
        return dict(citation_uid=str(uuid4()), page=item.page, start=a, end=b, bbox=None)

    def header_context(self, where, name):
        """Check adjacent signs, units and competing totals without expanding a citation."""
        a, b = where["start"], where["end"]
        left, right = self.original[max(0, a - 32) : a], self.original[b : b + 32]
        text = self.original[a:b]
        line = self.original[self.original.rfind("\n", 0, a) + 1 : b]
        # Contradictory labels can refute a claim. They cannot supply a value.
        if name == "issue_date":
            if re.search(
                r"\b(?:due\s+date|payment\s+due|pay\s+by|fällig(?:keit|keitsdatum)?|zahlbar\s+bis|lieferdatum|leistungsdatum)\b",
                line,
                re.I,
            ):
                raise ReviewRequired("date_label_conflict")
            return set()
        if name == "total" and re.search(
            r"\b(?:sub[\s-]?total|zwischensumme|netto(?:betrag|summe)|net\s+amount)\b", line, re.I
        ):
            raise ReviewRequired("amount_label_conflict")
        if re.search(r"\d\s*(?:[€$£]|[A-Z]{3})?\s*\Z", text) and re.match(
            r"[ \t]*(?:[€$£]|[A-Z]{3})?[ \t]*[−)%\-]", right
        ):
            raise ReviewRequired("value_not_cited")
        label = re.match(r"^\s*([^\d:\n]{1,60})\s*:\s*", line)
        if label:
            # A copied label with a different value is still a conflict even
            # when the quoted amount itself occurs only once.
            pattern = r"^[ \t]*" + re.escape(label[1].strip()) + r"[ \t]*:"
            if len(re.findall(pattern, self.original, re.M | re.I)) > 1:
                raise ReviewRequired("amount_ambiguous")
        before = re.search(r"(?:[€$£]|[A-Z]{3})[ \t]*\Z", left)
        after = re.match(r"[ \t]*(?:[€$£]|[A-Z]{3}(?![A-Za-z]))", right)
        return (
            currencies(text)
            | currencies(before[0] if before else "")
            | currencies(after[0] if after else "")
        )


_MONTHS = {
    word: i
    for i, words in enumerate(
        (
            "jan january januar jänner jän",
            "feb february februar",
            "mar march märz mär mrz maerz",
            "apr april",
            "may mai",
            "jun june juni",
            "jul july juli",
            "aug august",
            "sep sept september",
            "oct october okt oktober",
            "nov november",
            "dec december dez dezember",
        ),
        1,
    )
    for word in words.split()
}
_MONTH = "(?:" + "|".join(_MONTHS) + r")\.?"
_DAY = r"[0-9]{1,2}"
_YEAR = r"[0-9]{4}"
_DATE = re.compile(
    rf"(?<![\w./-])(?:({_YEAR})-([0-9]{{2}})-([0-9]{{2}})"
    rf"|({_DAY})([./])({_DAY})\5({_YEAR})"
    rf"|({_DAY})\.?\s+({_MONTH}),?\s+({_YEAR})"
    rf"|({_MONTH})\s+({_DAY})(?:st|nd|rd|th)?,?\s+({_YEAR}))(?!\w|[./-]\d)"
)


def check_date(value, text, style):
    try:
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError()
    except ValueError:
        raise ReviewRequired("invalid_date") from None
    found = list(_DATE.finditer(text.casefold()))
    if len(found) != 1:
        raise ReviewRequired("date_ambiguous" if found else "date_not_cited")
    iso, month, day, a, sep, b, year, d1, m1, y1, m2, d2, y2 = found[0].groups()
    if iso:
        year = iso
    elif sep:
        if sep == "." and style in ("de", "auto"):
            day, month = a, b
        elif sep == "/":
            if int(a) <= 12 and int(b) <= 12 and int(a) != int(b):
                raise ReviewRequired("date_ambiguous")
            day, month = (a, b) if int(a) > 12 else (b, a)
        else:
            raise ReviewRequired("date_not_cited")
    else:
        day, month, year = d1 or d2, _MONTHS[(m1 or m2).rstrip(".")], y1 or y2
    if value != f"{int(year):04d}-{int(month):02d}-{int(day):02d}":
        raise ReviewRequired("date_not_cited")


_AMOUNT = re.compile(r"[0-9]+(?:[., \u202f\u00a0][0-9]+)*")
_NUMBER_FIELDS = {"subtotal", "tax", "total", "quantity", "unit_price", "tax_rate"}


def check_amount(value, text, style, *, line=False, rate=False):
    if not re.fullmatch(r"-?(?:0|[1-9][0-9]{0,15})(?:\.[0-9]{1,6})?", value):
        raise ReviewRequired("invalid_amount")
    matches = list(_AMOUNT.finditer(text))
    # A line quote may include its printed row number. Header quotes must
    # isolate one amount, even when the proposed value occurs elsewhere.
    if (
        line
        and matches
        and re.fullmatch(r"\s*(?:row|pos\.?|position|line)\s+", text[: matches[0].start()], re.I)
    ):
        matches.pop(0)
    if len(matches) > 1:
        raise ReviewRequired("amount_ambiguous")
    for match in matches:
        raw = match.group()
        before, after = text[: match.start()], text[match.end() :]
        negative = before.endswith(("-", "−"))
        prefix = before[:-1] if negative else before
        if (
            re.search(r"[.,+−(\-]\s*(?:[€$£]|[A-Z]{3})?\s*$", prefix)
            or re.match(r"\s*(?:[€$£]|[A-Z]{3})?\s*(?:[)−\-]|[.,]\d)", after)
            or (after.lstrip().startswith("%") and not rate)
        ):
            continue
        options = set()
        for locale, grouping, decimal in (("en", ",", "."), ("de", ".", ",")):
            if style not in (locale, "auto"):
                continue
            for separator in (grouping, " ", "\u202f", "\u00a0"):
                whole = rf"(?:[0-9]+|[0-9]{{1,3}}(?:{re.escape(separator)}[0-9]{{3}})+)"
                if re.fullmatch(whole + rf"(?:{re.escape(decimal)}[0-9]+)?", raw):
                    amount = raw.replace(separator, "").replace(decimal, ".")
                    options.add(("-" if negative else "") + amount)
        if len(options) > 1:
            raise ReviewRequired("amount_ambiguous")
        if value in options:
            return
    raise ReviewRequired("value_not_cited")


def currencies(text):
    # Currency codes commonly printed alongside amounts. Unknown dollar
    # denominations need a printed code, even when the provider is confident.
    codes = set(
        re.findall(
            r"(?<![A-Z])(?:EUR|USD|GBP|CAD|CHF|AUD|NZD|JPY|CNY|MXN|INR|PLN|CZK|SEK|NOK|DKK)(?![A-Z])",
            text,
        )
    )
    if "€" in text:
        codes.add("EUR")
    if "US$" in text:
        codes.add("USD")
    return codes


def verify(fact, text, style, *, line=False):
    """Validate against the cited source. Visual claims remain review-only."""
    name, value = fact.name, fact.value
    if name in _NUMBER_FIELDS:
        check_amount(value, text, style, line=line, rate=name == "tax_rate")
    elif name == "issue_date":
        check_date(value, text, style)
    elif name == "currency":
        if currencies(text) - {value}:
            raise ReviewRequired("currency_conflict")
        if not (value == "EUR" and "€" in text or value == "USD" and "US$" in text):
            validate_value(fact.model_copy(update={"quote": text}))
    elif name == "amount_basis":
        if value not in ("net", "gross") or not re.search(rf"\b{value}\b", text.lower()):
            raise ReviewRequired("invalid_basis")
    else:
        printed = " ".join(text.split())
        if name in ("document_number", "supplier_tax_id", "buyer_tax_id"):
            if not re.search(r"(?<![\w./\-])" + re.escape(value) + r"(?![\w/\-]|\.\w)", printed):
                raise ReviewRequired("value_not_cited")
            validate_value(fact.model_copy(update={"quote": printed}))
        elif name == "description":
            if value not in printed:
                raise ReviewRequired("description_not_cited")
        else:
            validate_value(fact.model_copy(update={"quote": printed}))

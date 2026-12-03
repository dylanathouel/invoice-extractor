"""Generate the synthetic evaluation dataset: documents + ground truth (ADR 0014).

Every company, person, number and amount is invented. Each case tests one
thing a real extractor gets wrong (layout, language, scan quality, a value
printed wrong on purpose...), named in its tags.

The ground truth is what is PRINTED, built from the same data that draws the
document, so it is right by construction (no hand labelling mistakes).

Usage (macOS, uses a system font that covers Hebrew):
    uv run python scripts/make_dataset.py
"""

import json
import random
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from make_samples import FONT_PATH, rtl
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from invoice_extractor.domain.models import ExtractedDocument

OUTPUT_DIR = Path(__file__).resolve().parent.parent / "eval" / "dataset"
A4 = (1240, 1754)  # 150 dpi
NARROW = (620, 1300)  # thermal till receipt


def with_check_digit(first_eight: str) -> str:
    """Complete 8 digits into a VAT number that passes the check digit."""
    total = 0
    for i, char in enumerate(first_eight):
        product = int(char) * (1 if i % 2 == 0 else 2)
        total += product // 10 + product % 10
    return first_eight + str((10 - total % 10) % 10)


# --- Fictitious parties ----------------------------------------------------------


@dataclass(frozen=True)
class Party:
    he: str
    en: str
    vat: str | None


SHAKED = Party(
    'שקד מערכות דמו בע"מ', "Shaked Demo Systems Ltd", with_check_digit("51555555")
)
OREN = Party(
    'אורן הנדסה דמו בע"מ', "Oren Demo Engineering Ltd", with_check_digit("51388420")
)
CAFE = Party('קפה דמו בע"מ', "Demo Cafe Ltd", with_check_digit("51602117"))
YAEL = Party(
    "יעל כהן צילום דמו", "Yael Cohen Demo Photography", with_check_digit("03478512")
)
BETA = Party(
    'בטא ייעוץ דמו בע"מ', "Beta Demo Consulting Ltd", with_check_digit("51432198")
)
DELTA = Party(
    'דלתא סחר דמו בע"מ', "Delta Demo Trading Ltd", with_check_digit("51290877")
)
DANA = Party("דנה לוי", "Dana Levi", None)  # a private person: no VAT number

TITLES = {
    "tax_invoice": ("חשבונית מס", "Tax Invoice"),
    "tax_invoice_receipt": ("חשבונית מס קבלה", "Tax Invoice / Receipt"),
    "receipt": ("קבלה", "Receipt"),
}
PAYMENT_LABELS = {
    "cash": ("מזומן", "Cash"),
    "credit_card": ("כרטיס אשראי", "Credit card"),
    "bank_transfer": ("העברה בנקאית", "Bank transfer"),
    "cheque": ("צ'ק", "Cheque"),
}
SYMBOLS = {"ILS": "₪", "USD": "$", "EUR": "€"}


@dataclass
class Spec:
    """One case: the data, and how it is printed."""

    id: str
    tags: list[str]
    layout: str  # he_rows | en_rows | he_table | bilingual | narrow
    doc_type: str
    number: str
    issued: date
    issuer: Party
    customer: Party | None
    items: list[tuple[str, int, Decimal]]  # description, quantity, unit price
    vat_rate: Decimal | None = Decimal("0.18")
    currency: str = "ILS"
    allocation: str | None = None
    payment: str | None = None  # a PaymentMethod value, or "Bit"/"PayPal" -> other
    # Printing variations (the truth stays the same unless said otherwise)
    date_format: str = "%d/%m/%Y"
    vat_number_style: str = "plain"  # plain | hyphens
    whole_amounts: bool = False  # "12,000" instead of "12,000.00"
    vat_amount_printed: Decimal | None = None  # a wrong VAT amount, printed as is
    issuer_vat_printed: str | None = None  # a VAT number with a bad check digit
    exempt_dealer: bool = False  # עוסק פטור: no VAT on the document
    scan: bool = False
    # Hard tier: distractors and values that must NOT be computed
    heavy_scan: bool = False  # low resolution, blur, skew: digits get confused
    due_date: date | None = None  # a second date, printed before the issue date
    order_number: str | None = None  # a second number, printed before ours
    discount: Decimal | None = None  # the subtotal is AFTER the discount
    rounding: Decimal | None = None  # cash rounding: the total is after it
    # Shop receipt: prices include VAT, only "of which VAT" is printed. The
    # subtotal is not on the document: it must stay null, not be computed.
    vat_included_only: bool = False
    ils_rate: Decimal | None = None  # a foreign invoice also showing ILS

    # --- The truth ---------------------------------------------------------------

    @property
    def items_total(self) -> Decimal:
        return sum((qty * price for _, qty, price in self.items), Decimal(0))

    @property
    def subtotal(self) -> Decimal:
        if self.vat_included_only:  # prices include VAT: net = gross - VAT
            return self.items_total - self.vat_amount
        return self.items_total - (self.discount or 0)

    @property
    def vat_amount(self) -> Decimal | None:
        if self.vat_rate is None:
            return None
        if self.vat_amount_printed is not None:
            return self.vat_amount_printed
        if self.vat_included_only:  # the VAT part of a VAT-inclusive price
            gross = self.items_total
            return (gross * self.vat_rate / (1 + self.vat_rate)).quantize(
                Decimal("0.01")
            )
        return (self.subtotal * self.vat_rate).quantize(Decimal("0.01"))

    @property
    def total(self) -> Decimal:
        if self.vat_included_only:
            return self.items_total + (self.rounding or 0)
        return self.subtotal + (self.vat_amount or 0) + (self.rounding or 0)

    @property
    def issuer_vat(self) -> str:
        return self.issuer_vat_printed or self.issuer.vat

    @property
    def payment_value(self) -> str | None:
        if self.payment is None:
            return None
        return self.payment if self.payment in PAYMENT_LABELS else "other"

    def issuer_name(self) -> str:
        return self.issuer.en if self.layout == "en_rows" else self.issuer.he

    def customer_name(self) -> str | None:
        if self.customer is None:
            return None
        return self.customer.en if self.layout == "en_rows" else self.customer.he

    def expected(self) -> ExtractedDocument:
        with_vat = self.vat_rate is not None
        return ExtractedDocument(
            document_type=self.doc_type,
            document_number=self.number,
            issue_date=self.issued,
            issuer_name=self.issuer_name(),
            issuer_vat_number=self.issuer_vat,
            customer_name=self.customer_name(),
            customer_vat_number=self.customer.vat if self.customer else None,
            subtotal=None if self.vat_included_only or not with_vat else self.subtotal,
            vat_rate=self.vat_rate,
            vat_amount=self.vat_amount,
            total=self.total,
            currency=self.currency,
            allocation_number=self.allocation,
            payment_method=self.payment_value,
        )

    def also_accepted(self) -> dict[str, list[str]]:
        # The bilingual layout prints both names: both are right.
        if self.layout != "bilingual":
            return {}
        accepted = {"issuer_name": [self.issuer.en]}
        if self.customer is not None:
            accepted["customer_name"] = [self.customer.en]
        return accepted

    # --- How values are printed --------------------------------------------------

    def money(self, value: Decimal, symbol: bool = False) -> str:
        text = f"{value:,.0f}" if self.whole_amounts else f"{value:,.2f}"
        if symbol:
            text = f"{SYMBOLS[self.currency]}{text}"
        return text

    def vat_number(self, number: str) -> str:
        if self.vat_number_style == "hyphens":
            return f"{number[:3]}-{number[3:6]}-{number[6:]}"
        return number

    def printed_date(self) -> str:
        return self.issued.strftime(self.date_format)


# --- Drawing -------------------------------------------------------------------------


class Page:
    """A blank page with helpers to write rows, right to left or left to right."""

    def __init__(self, size: tuple[int, int], font_size: int = 32) -> None:
        self.image = Image.new("RGB", size, "white")
        self.draw = ImageDraw.Draw(self.image)
        self.width = size[0]
        self.margin = 90 if size == A4 else 40
        self.font = ImageFont.truetype(FONT_PATH, font_size)
        self.small = ImageFont.truetype(FONT_PATH, int(font_size * 0.8))
        self.big = ImageFont.truetype(FONT_PATH, int(font_size * 1.75))
        self.y = 40
        self.line_height = int(font_size * 1.75)
        # Watermark: make it obvious this is not a real document.
        self.text_left("SAMPLE - FICTITIOUS DOCUMENT", self.small, fill="red")
        self.y += 40

    @property
    def right(self) -> int:
        return self.width - self.margin

    def text_left(self, text: str, font=None, fill="black") -> None:
        self.draw.text((self.margin, self.y), text, font=font or self.font, fill=fill)

    def text_right(self, text: str, font=None) -> None:
        self.draw.text(
            (self.right, self.y),
            text,
            font=font or self.font,
            fill="black",
            anchor="ra",
        )

    def text_centre(self, text: str, font=None) -> None:
        self.draw.text(
            (self.width // 2, self.y),
            text,
            font=font or self.font,
            fill="black",
            anchor="ma",
        )

    def title(self, text: str, hebrew: bool) -> None:
        if hebrew:
            self.text_right(rtl(text), self.big)
        else:
            self.text_left(text, self.big)
        self.y += int(self.line_height * 2)

    def row_rtl(self, label: str, value: str, font=None) -> None:
        """Hebrew row: label on the right, value on the left."""
        self.text_right(rtl(label), font)
        value = rtl(value) if any("֐" <= c <= "׿" for c in value) else value
        self.text_left(value, font)
        self.y += self.line_height

    def row_ltr(self, label: str, value: str, font=None) -> None:
        """English row: label on the left, value on the right."""
        self.text_left(label, font)
        self.text_right(value, font)
        self.y += self.line_height

    def rule(self) -> None:
        self.y += self.line_height // 3
        self.draw.line((self.margin, self.y, self.right, self.y), fill="black", width=2)
        self.y += self.line_height // 2

    def table(self, headers: list[str], rows: list[list[str]], hebrew: bool) -> None:
        """Columns spread across the page; Hebrew tables read right to left."""
        columns = len(headers)
        step = (self.right - self.margin) // columns
        xs = [self.margin + step * i + step - 10 for i in range(columns)]
        if hebrew:
            xs = xs[::-1]  # first column on the right
        for cells, font in [(headers, self.small), *[(row, self.font) for row in rows]]:
            for x, cell in zip(xs, cells, strict=True):
                text = rtl(cell) if hebrew else cell
                self.draw.text((x, self.y), text, font=font, fill="black", anchor="ra")
            self.y += self.line_height
        self.rule()


def draw_he_rows(spec: Spec, page: Page, table: bool = False) -> None:
    page.title(TITLES[spec.doc_type][0], hebrew=True)
    issuer_label = "עוסק פטור" if spec.exempt_dealer else "ח.פ."
    page.row_rtl(spec.issuer.he, "")
    page.row_rtl(issuer_label, spec.vat_number(spec.issuer_vat))
    page.row_rtl("כתובת", "רחוב הדמו 12, תל אביב")
    page.row_rtl("טלפון", "03-5551234")  # a number that is NOT a VAT number
    page.rule()
    if spec.order_number:
        page.row_rtl("הזמנה מס'", spec.order_number)
    page.row_rtl("מספר מסמך", spec.number)
    if spec.due_date:
        page.row_rtl("לתשלום עד", spec.due_date.strftime(spec.date_format))
    page.row_rtl("תאריך", spec.printed_date())
    if spec.customer is not None:
        page.row_rtl("לכבוד", spec.customer.he)
        if spec.customer.vat:
            page.row_rtl("ח.פ. לקוח", spec.vat_number(spec.customer.vat))
    page.rule()
    if table:
        page.table(
            ["תיאור", "כמות", "מחיר יחידה", 'סה"כ'],
            [
                [desc, str(qty), spec.money(price), spec.money(qty * price)]
                for desc, qty, price in spec.items
            ],
            hebrew=True,
        )
    else:
        for desc, qty, price in spec.items:
            page.row_rtl(desc, spec.money(qty * price))
        page.rule()
    if spec.discount:
        page.row_rtl('סה"כ שורות', spec.money(spec.items_total))
        page.row_rtl("הנחה", f"-{spec.money(spec.discount)}")
    if spec.vat_rate is not None:
        rate = f"{spec.vat_rate * 100:.0f}%"
        page.row_rtl('סה"כ לפני מע"מ', spec.money(spec.subtotal))
        page.row_rtl(f'מע"מ {rate}', spec.money(spec.vat_amount))
    if spec.rounding:
        page.row_rtl("עיגול", spec.money(spec.rounding))
    page.row_rtl('סה"כ לתשלום', spec.money(spec.total, symbol=True))
    if spec.allocation:
        page.row_rtl("מספר הקצאה", spec.allocation)
    if spec.payment:
        label = PAYMENT_LABELS.get(spec.payment, (spec.payment,))[0]
        page.row_rtl("אמצעי תשלום", label)
    if spec.exempt_dealer:
        page.y += page.line_height
        page.text_right(rtl('עוסק פטור - אין לגבות מע"מ'), page.small)


def draw_en_rows(spec: Spec, page: Page) -> None:
    page.title(TITLES[spec.doc_type][1], hebrew=False)
    page.row_ltr(spec.issuer.en, "")
    page.row_ltr("Company No.", spec.vat_number(spec.issuer_vat))
    page.row_ltr("Address", "12 Demo Street, Tel Aviv")
    page.row_ltr("Tel.", "+972-3-555-1234")
    page.rule()
    page.row_ltr("Invoice No.", spec.number)
    page.row_ltr("Date", spec.printed_date())
    if spec.customer is not None:
        page.row_ltr("Bill to", spec.customer.en)
        if spec.customer.vat:
            page.row_ltr("Customer VAT No.", spec.vat_number(spec.customer.vat))
    page.rule()
    for desc, qty, price in spec.items:
        page.row_ltr(f"{desc} x{qty}", spec.money(qty * price))
    page.rule()
    if spec.vat_rate is not None:
        page.row_ltr(f"Subtotal ({spec.currency})", spec.money(spec.subtotal))
        page.row_ltr(f"VAT {spec.vat_rate * 100:.0f}%", spec.money(spec.vat_amount))
    page.row_ltr("Total", f"{spec.money(spec.total)} {spec.currency}")
    if spec.ils_rate:
        in_ils = spec.total * spec.ils_rate
        page.row_ltr(f"Total in ILS (rate {spec.ils_rate})", f"₪{in_ils:,.2f}")
        page.row_ltr("VAT in ILS", f"₪{spec.vat_amount * spec.ils_rate:,.2f}")
    if spec.allocation:
        page.row_ltr("Allocation No.", spec.allocation)
    if spec.payment:
        label = PAYMENT_LABELS.get(spec.payment, (None, spec.payment))[1]
        page.row_ltr("Paid by", label)


def draw_bilingual(spec: Spec, page: Page) -> None:
    he_title, en_title = TITLES[spec.doc_type]
    page.title(he_title, hebrew=True)
    page.text_left(en_title, page.big)
    page.y += page.line_height * 2
    page.row_rtl(spec.issuer.he, spec.issuer.en)
    page.row_rtl("ח.פ. / Company No.", spec.vat_number(spec.issuer_vat))
    page.rule()
    page.row_rtl("מספר / No.", spec.number)
    page.row_rtl("תאריך / Date", spec.printed_date())
    if spec.customer is not None:
        page.row_rtl(spec.customer.he, spec.customer.en)
        if spec.customer.vat:
            page.row_rtl("ח.פ. לקוח / Customer No.", spec.vat_number(spec.customer.vat))
    page.rule()
    for desc, qty, price in spec.items:
        page.row_rtl(desc, spec.money(qty * price))
    page.rule()
    rate = f"{spec.vat_rate * 100:.0f}%"
    page.row_rtl('סה"כ לפני מע"מ / Subtotal', spec.money(spec.subtotal))
    page.row_rtl(f'מע"מ / VAT {rate}', spec.money(spec.vat_amount))
    page.row_rtl('סה"כ / Total', spec.money(spec.total, symbol=True))
    if spec.allocation:
        page.row_rtl("מספר הקצאה / Allocation No.", spec.allocation)
    if spec.payment:
        page.row_rtl("תשלום / Payment", PAYMENT_LABELS[spec.payment][1])


def draw_narrow(spec: Spec, page: Page) -> None:
    """A till receipt: centred header, short rows, card digits as a distractor."""
    page.text_centre(rtl(spec.issuer.he), page.big)
    page.y += page.line_height * 2
    label = "עוסק פטור" if spec.exempt_dealer else "עוסק מורשה"
    page.text_centre(rtl(f"{label} {spec.vat_number(spec.issuer_vat)}"))
    page.y += page.line_height
    page.text_centre("03-5551234")
    page.y += page.line_height * 1.5
    page.text_centre(rtl(TITLES[spec.doc_type][0]), page.big)
    page.y += page.line_height * 2
    page.row_rtl("מס'", spec.number)
    page.row_rtl("תאריך", f"{spec.printed_date()} 14:32")
    page.rule()
    for desc, qty, price in spec.items:
        page.row_rtl(f"{desc} x{qty}", spec.money(qty * price))
    page.rule()
    if spec.rounding:
        page.row_rtl("עיגול", spec.money(spec.rounding))
    rate = f"{(spec.vat_rate or 0) * 100:.0f}%"
    if spec.vat_included_only:
        page.row_rtl('סה"כ', spec.money(spec.total, symbol=True), page.big)
        page.y += page.line_height // 2  # the big font is taller
        page.row_rtl(f'מתוכו מע"מ {rate}', spec.money(spec.vat_amount))
    else:
        if spec.vat_rate is not None:
            page.row_rtl('לפני מע"מ', spec.money(spec.subtotal))
            page.row_rtl(f'מע"מ {rate}', spec.money(spec.vat_amount))
        page.row_rtl('סה"כ', spec.money(spec.total, symbol=True), page.big)
    page.y += page.line_height // 2
    if spec.payment == "credit_card":
        page.row_rtl("אשראי", "****4417")  # card digits, not a document number
    elif spec.payment:
        page.row_rtl("תשלום", PAYMENT_LABELS.get(spec.payment, (spec.payment,))[0])
    page.y += page.line_height
    page.text_centre(rtl("תודה ולהתראות"))


def scanned(image: Image.Image, seed: int, heavy: bool = False) -> Image.Image:
    """Make a clean render look like a phone photo of paper.

    heavy: a bad photo (low resolution, more blur and skew, faded ink).
    """
    rng = random.Random(seed)
    # More skew would shift labels and values by a whole row: then even a
    # human could not pair them, and the ground truth would be a guess.
    angle = rng.uniform(1.8, 2.4) if heavy else rng.uniform(-2.0, 2.0)
    image = image.rotate(angle, expand=True, fillcolor="white")
    image = image.filter(ImageFilter.GaussianBlur(1.6 if heavy else 0.9))
    noise = Image.effect_noise(image.size, 40).convert("RGB")
    image = Image.blend(image, noise, 0.2 if heavy else 0.12)
    if heavy:
        gray = image.convert("L").point(lambda v: min(255, int(v * 0.6 + 95)))
        return gray.resize((gray.width * 2 // 5, gray.height * 2 // 5))
    gray = image.convert("L").point(lambda v: min(255, int(v * 0.92 + 18)))
    return gray.resize((gray.width * 3 // 4, gray.height * 3 // 4))


def render(spec: Spec, seed: int) -> str:
    """Draw the document, save it, return its file name."""
    size = NARROW if spec.layout == "narrow" else A4
    page = Page(size, font_size=26 if spec.layout == "narrow" else 32)
    {
        "he_rows": draw_he_rows,
        "he_table": lambda s, p: draw_he_rows(s, p, table=True),
        "en_rows": draw_en_rows,
        "bilingual": draw_bilingual,
        "narrow": draw_narrow,
    }[spec.layout](spec, page)
    if spec.scan or spec.heavy_scan:
        name = f"{spec.id}.jpg"
        image = scanned(page.image, seed, heavy=spec.heavy_scan)
        image.save(OUTPUT_DIR / name, quality=40 if spec.heavy_scan else 55)
    else:
        name = f"{spec.id}.png"
        page.image.convert("L").save(OUTPUT_DIR / name, optimize=True)
    return name


# --- The cases -------------------------------------------------------------------------

D = Decimal
SOFTWARE = [("פיתוח תוכנה - אוקטובר", 1, D("12000.00"))]


def cases() -> list[Spec]:
    return [
        Spec(
            "ti_he_clean",
            ["hebrew", "tax_invoice", "clean"],
            "he_rows",
            "tax_invoice",
            "2026-0137",
            date(2026, 10, 15),
            SHAKED,
            BETA,
            SOFTWARE,
            allocation="104857395",
        ),
        Spec(
            "ti_he_2024_vat17",
            ["hebrew", "tax_invoice", "old_rate"],
            "he_rows",
            "tax_invoice",
            "2024-0981",
            date(2024, 11, 3),
            OREN,
            BETA,
            [("תכנון קונסטרוקציה", 1, D("8400.00"))],
            vat_rate=D("0.17"),
        ),
        Spec(
            "ti_he_missing_allocation",
            ["hebrew", "tax_invoice", "trap_absent_value"],
            "he_rows",
            "tax_invoice",
            "2026-0142",
            date(2026, 11, 2),
            SHAKED,
            BETA,
            [("רישיונות תוכנה", 1, D("8000.00"))],
        ),
        Spec(
            "ti_he_wrong_vat_amount",
            ["hebrew", "tax_invoice", "trap_printed_error"],
            "he_rows",
            "tax_invoice",
            "2026-0150",
            date(2026, 7, 21),
            OREN,
            DELTA,
            [("פיקוח הנדסי", 1, D("3500.00"))],
            vat_amount_printed=D("665.00"),
        ),
        Spec(
            "ti_he_private_customer",
            ["hebrew", "tax_invoice", "b2c"],
            "he_rows",
            "tax_invoice",
            "2026-0155",
            date(2026, 8, 9),
            SHAKED,
            DANA,
            [("התקנת מחשב", 1, D("750.00"))],
        ),
        Spec(
            "ti_he_table_items",
            ["hebrew", "tax_invoice", "table"],
            "he_table",
            "tax_invoice",
            "INV-30412",
            date(2026, 9, 30),
            OREN,
            DELTA,
            [
                ("שעות הנדסה", 12, D("450.00")),
                ("נסיעות", 3, D("120.00")),
                ("שרטוטים", 2, D("900.00")),
                ("הדפסה", 40, D("2.50")),
            ],
            allocation="208376154",
        ),
        Spec(
            "ti_en_usd",
            ["english", "tax_invoice", "foreign_currency"],
            "en_rows",
            "tax_invoice",
            "SDS-2026-077",
            date(2026, 6, 18),
            SHAKED,
            DELTA,
            [("Cloud migration", 1, D("4200.00")), ("Support hours", 6, D("95.00"))],
            currency="USD",
        ),
        Spec(
            "ti_en_eur_private",
            ["english", "tax_invoice", "foreign_currency", "b2c"],
            "en_rows",
            "tax_invoice",
            "OE-1189",
            date(2025, 12, 1),
            OREN,
            DANA,
            [("Home inspection", 1, D("640.00"))],
            currency="EUR",
        ),
        Spec(
            "ti_bilingual",
            ["bilingual", "tax_invoice"],
            "bilingual",
            "tax_invoice",
            "2026-0161",
            date(2026, 10, 1),
            SHAKED,
            BETA,
            [("פיתוח תוכנה / Software development", 1, D("6000.00"))],
            allocation="311902846",
        ),
        Spec(
            "ti_he_scan",
            ["hebrew", "tax_invoice", "scan"],
            "he_rows",
            "tax_invoice",
            "2026-0170",
            date(2026, 11, 12),
            SHAKED,
            BETA,
            [("ייעוץ טכני", 1, D("9800.00"))],
            allocation="405118273",
            scan=True,
        ),
        Spec(
            "ti_he_table_scan",
            ["hebrew", "tax_invoice", "table", "scan"],
            "he_table",
            "tax_invoice",
            "INV-30455",
            date(2026, 3, 14),
            OREN,
            BETA,
            [("שעות הנדסה", 20, D("450.00")), ("ביקור באתר", 2, D("600.00"))],
            allocation="187364920",
            scan=True,
        ),
        Spec(
            "tir_he_credit_card",
            ["hebrew", "tax_invoice_receipt"],
            "he_rows",
            "tax_invoice_receipt",
            "70021",
            date(2026, 5, 6),
            SHAKED,
            DANA,
            [("מקלדת ועכבר", 1, D("420.00"))],
            payment="credit_card",
        ),
        Spec(
            "tir_he_bit",
            ["hebrew", "tax_invoice_receipt", "payment_other"],
            "he_rows",
            "tax_invoice_receipt",
            "70045",
            date(2026, 6, 22),
            YAEL,
            DANA,
            [("צילום אירוע", 1, D("1500.00"))],
            payment="Bit",
        ),
        Spec(
            "tir_en_bank_transfer",
            ["english", "tax_invoice_receipt"],
            "en_rows",
            "tax_invoice_receipt",
            "R-5521",
            date(2025, 4, 17),
            OREN,
            DELTA,
            [("Structural report", 1, D("2800.00"))],
            payment="bank_transfer",
        ),
        Spec(
            "r_he_exempt_cash",
            ["hebrew", "receipt", "exempt_dealer"],
            "he_rows",
            "receipt",
            "1043",
            date(2026, 2, 11),
            YAEL,
            DANA,
            [("צילומי משפחה", 1, D("900.00"))],
            vat_rate=None,
            payment="cash",
            exempt_dealer=True,
        ),
        Spec(
            "r_he_cheque",
            ["hebrew", "receipt"],
            "he_rows",
            "receipt",
            "1051",
            date(2026, 4, 2),
            YAEL,
            BETA,
            [("תשלום עבור חשבונית 2026-0120", 1, D("2360.00"))],
            vat_rate=None,
            payment="cheque",
            exempt_dealer=True,
        ),
        Spec(
            "r_narrow_credit",
            ["hebrew", "receipt", "narrow"],
            "narrow",
            "tax_invoice_receipt",
            "000873",
            date(2026, 9, 4),
            CAFE,
            None,
            [("קפה הפוך", 2, D("12.71")), ("מאפה", 1, D("15.25"))],
            payment="credit_card",
        ),
        Spec(
            "ti_he_short_date",
            ["hebrew", "tax_invoice", "date_format"],
            "he_rows",
            "tax_invoice",
            "2026-0099",
            date(2026, 3, 5),
            OREN,
            BETA,
            [("בדיקת קרקע", 1, D("2100.00"))],
            date_format="%d.%m.%y",
        ),
        Spec(
            "ti_he_bad_vat_number",
            ["hebrew", "tax_invoice", "trap_printed_error"],
            "he_rows",
            "tax_invoice",
            "2026-0177",
            date(2026, 10, 27),
            SHAKED,
            BETA,
            [("תחזוקת שרתים", 1, D("1800.00"))],
            issuer_vat_printed="515555556",
        ),
        Spec(
            "ti_he_hyphen_vat",
            ["hebrew", "tax_invoice", "vat_number_format"],
            "he_rows",
            "tax_invoice",
            "2026-0181",
            date(2026, 11, 20),
            OREN,
            DELTA,
            [("ייעוץ הנדסי", 1, D("4300.00"))],
            vat_number_style="hyphens",
        ),
        Spec(
            "ti_he_whole_amounts",
            ["hebrew", "tax_invoice", "amount_format"],
            "he_rows",
            "tax_invoice",
            "2026-0190",
            date(2026, 7, 1),
            SHAKED,
            BETA,
            [("פיתוח אתר", 1, D("15000.00"))],
            whole_amounts=True,
            allocation="290571836",
        ),
        Spec(
            "tir_narrow_scan",
            ["hebrew", "tax_invoice_receipt", "narrow", "scan"],
            "narrow",
            "tax_invoice_receipt",
            "000912",
            date(2026, 11, 28),
            CAFE,
            None,
            [("סלט", 1, D("49.15")), ("לימונדה", 2, D("12.71"))],
            payment="cash",
            scan=True,
        ),
        *hard_cases(),
    ]


def hard_cases() -> list[Spec]:
    """Added after the first benchmark, where every model scored ~100% on the
    cases above (ceiling effect, ADR 0014). These target what models really
    get wrong: picking the wrong one of two similar values, computing a value
    that is not printed, and reading bad photos."""
    return [
        Spec(
            "hard_due_date",
            ["hebrew", "tax_invoice", "hard", "distractor"],
            "he_rows",
            "tax_invoice",
            "2026-0201",
            date(2026, 11, 3),
            OREN,
            BETA,
            [("ייעוץ הנדסי - נובמבר", 1, D("6200.00"))],
            allocation="377120984",
            due_date=date(2026, 12, 3),
        ),
        Spec(
            "hard_order_number",
            ["hebrew", "tax_invoice", "hard", "distractor"],
            "he_rows",
            "tax_invoice",
            "2026-0207",
            date(2026, 11, 9),
            SHAKED,
            DELTA,
            [("רישיונות שנתיים", 1, D("3900.00"))],
            order_number="PO-44718",
        ),
        Spec(
            "hard_discount",
            ["hebrew", "tax_invoice", "hard", "table"],
            "he_table",
            "tax_invoice",
            "INV-30501",
            date(2026, 10, 19),
            OREN,
            BETA,
            [("שעות הנדסה", 10, D("450.00")), ("שרטוטים", 3, D("900.00"))],
            discount=D("720.00"),
        ),
        Spec(
            "hard_vat_included",
            ["hebrew", "tax_invoice_receipt", "hard", "narrow", "trap_absent_value"],
            "narrow",
            "tax_invoice_receipt",
            "000955",
            date(2026, 12, 1),
            CAFE,
            None,
            [("ארוחת בוקר", 2, D("49.00"))],
            payment="credit_card",
            vat_included_only=True,
        ),
        Spec(
            "hard_rounding",
            ["hebrew", "tax_invoice_receipt", "hard", "narrow"],
            "narrow",
            "tax_invoice_receipt",
            "000961",
            date(2026, 12, 2),
            CAFE,
            None,
            [("סלט", 1, D("49.15")), ("לימונדה", 2, D("12.71"))],
            payment="cash",
            rounding=D("0.01"),
        ),
        Spec(
            "hard_usd_with_ils",
            ["english", "tax_invoice", "hard", "foreign_currency", "distractor"],
            "en_rows",
            "tax_invoice",
            "SDS-2026-102",
            date(2026, 11, 24),
            SHAKED,
            DELTA,
            [("Data platform setup", 1, D("6400.00"))],
            currency="USD",
            ils_rate=D("3.69"),
        ),
        Spec(
            "hard_heavy_scan_table",
            ["hebrew", "tax_invoice", "hard", "table", "scan"],
            "he_table",
            "tax_invoice",
            "INV-30588",
            date(2026, 8, 27),
            OREN,
            DELTA,
            [("שעות הנדסה", 16, D("450.00")), ("נסיעות", 5, D("120.00"))],
            allocation="268013957",
            heavy_scan=True,
        ),
        Spec(
            "hard_heavy_scan_narrow",
            ["hebrew", "tax_invoice_receipt", "hard", "narrow", "scan"],
            "narrow",
            "tax_invoice_receipt",
            "000968",
            date(2026, 9, 16),
            CAFE,
            None,
            [("קפה הפוך", 3, D("12.71")), ("עוגה", 2, D("23.73"))],
            payment="credit_card",
            heavy_scan=True,
        ),
    ]


def main() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    for old in OUTPUT_DIR.iterdir():  # regenerate from scratch
        if old.suffix in {".png", ".jpg", ".json"}:
            old.unlink()
    for seed, spec in enumerate(cases()):
        file_name = render(spec, seed)
        case = {
            "file": file_name,
            "tags": spec.tags,
            "expected": spec.expected().model_dump(mode="json"),
            "also_accepted": spec.also_accepted(),
        }
        text = json.dumps(case, indent=2, ensure_ascii=False) + "\n"
        (OUTPUT_DIR / f"{spec.id}.json").write_text(text, encoding="utf-8")
    print(f"{len(cases())} cases written to {OUTPUT_DIR}")


if __name__ == "__main__":
    main()

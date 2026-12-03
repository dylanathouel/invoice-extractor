"""Generate FICTITIOUS sample invoices as PNG images, for demos and manual runs.

Every company, number and amount here is invented. Real invoices never go in
the repository (they live in data/, which is gitignored).

Usage (macOS, uses a system font that covers Hebrew):
    uv run python scripts/make_samples.py
"""

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT_PATH = "/System/Library/Fonts/Supplemental/Arial Unicode.ttf"
OUTPUT_DIR = Path(__file__).resolve().parent.parent / "samples"

WIDTH, HEIGHT = 1240, 1754  # A4 at 150 dpi
MARGIN = 90


def _is_hebrew(word: str) -> bool:
    return any("֐" <= char <= "׿" for char in word)


def _direction(word: str) -> str:
    if _is_hebrew(word):
        return "rtl"
    if any(char.isalnum() for char in word):
        return "ltr"
    return "neutral"  # "/", "-": its own run, so it stays between its neighbours


def rtl(text: str) -> str:
    """Prepare a right-to-left line for Pillow, which draws left to right.

    Pillow without libraqm has no bidi support. Poor man's bidi: cut the line
    into runs of Hebrew words and runs of Latin words or numbers, then
    reverse the order of the runs. Inside a Hebrew run, words and letters
    are reversed; a Latin run ("Company No.", "18%") keeps its order.
    """
    runs: list[tuple[str, list[str]]] = []
    for word in text.split(" "):
        direction = _direction(word)
        if runs and runs[-1][0] == direction != "neutral":
            runs[-1][1].append(word)
        else:
            runs.append((direction, [word]))
    parts = []
    for direction, words in reversed(runs):
        if direction == "rtl":
            parts.append(" ".join(word[::-1] for word in reversed(words)))
        else:
            parts.append(" ".join(words))
    return " ".join(parts)


def draw_invoice(
    path: Path,
    *,
    title: str,
    header: list[tuple[str, str]],
    lines: list[tuple[str, str]],
    footer: list[tuple[str, str]],
) -> None:
    image = Image.new("RGB", (WIDTH, HEIGHT), "white")
    draw = ImageDraw.Draw(image)
    big = ImageFont.truetype(FONT_PATH, 56)
    normal = ImageFont.truetype(FONT_PATH, 32)
    small = ImageFont.truetype(FONT_PATH, 26)
    right = WIDTH - MARGIN

    # Watermark: make it obvious this is not a real document.
    draw.text((MARGIN, 40), "SAMPLE - FICTITIOUS DOCUMENT", font=small, fill="red")

    y = 120
    draw.text((right, y), rtl(title), font=big, fill="black", anchor="ra")
    y += 120

    def row(label: str, value: str, font: ImageFont.FreeTypeFont) -> None:
        nonlocal y
        draw.text((right, y), rtl(label), font=font, fill="black", anchor="ra")
        draw.text((MARGIN, y), value, font=font, fill="black", anchor="la")
        y += 56

    for label, value in header:
        row(label, value, normal)

    y += 30
    draw.line((MARGIN, y, right, y), fill="black", width=2)
    y += 30
    for label, value in lines:
        row(label, value, normal)
    y += 30
    draw.line((MARGIN, y, right, y), fill="black", width=2)
    y += 30
    for label, value in footer:
        row(label, value, normal)

    image.save(path)


def main() -> None:
    OUTPUT_DIR.mkdir(exist_ok=True)

    # 1. A clean B2B tax invoice: every business rule passes.
    #    Oct 2026: VAT 18%, allocation threshold 5,000 ILS -> number required.
    draw_invoice(
        OUTPUT_DIR / "tax_invoice_clean.png",
        title="חשבונית מס",
        header=[
            ('שקד מערכות דמו בע"מ', "Shaked Demo Systems Ltd"),
            ("ח.פ.", "515555555"),
            ("מספר חשבונית", "2026-0137"),
            ("תאריך", "15/10/2026"),
            ("לכבוד", rtl('בטא ייעוץ דמו בע"מ')),
            ("ח.פ. לקוח", "514321983"),
        ],
        lines=[
            ("פיתוח תוכנה - אוקטובר", "12,000.00"),
        ],
        footer=[
            ('סה"כ לפני מע"מ', "12,000.00"),
            ('מע"מ 18%', "2,160.00"),
            ('סה"כ לתשלום', "14,160.00 ILS"),
            ("מספר הקצאה", "123456789"),
        ],
    )

    # 2. A tax invoice with problems the business rules must catch:
    #    old 17% rate in 2026, and no allocation number above the threshold.
    draw_invoice(
        OUTPUT_DIR / "tax_invoice_with_issues.png",
        title="חשבונית מס",
        header=[
            ('שקד מערכות דמו בע"מ', "Shaked Demo Systems Ltd"),
            ("ח.פ.", "515555555"),
            ("מספר חשבונית", "2026-0142"),
            ("תאריך", "02/11/2026"),
            ("לכבוד", rtl('בטא ייעוץ דמו בע"מ')),
            ("ח.פ. לקוח", "514321983"),
        ],
        lines=[
            ("רישיונות תוכנה", "8,000.00"),
        ],
        footer=[
            ('סה"כ לפני מע"מ', "8,000.00"),
            ('מע"מ 17%', "1,360.00"),
            ('סה"כ לתשלום', "9,360.00 ILS"),
        ],
    )

    print(f"Samples written to {OUTPUT_DIR}")


if __name__ == "__main__":
    main()

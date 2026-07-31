"""
Registru de Casă Processor — Claude Sonnet Vision → Excel
-----------------------------------------------------------
Extracts every line from a Romanian "REGISTRU DE CASĂ" (cash book, cod 14-4-7A)
into an Excel file with the exact columns printed on the sheet:
Nr. crt. | Nr. act casă | Nr. anexă | Explicații | Încasări | Plăți

Usage:
  1. pip install anthropic openpyxl pillow pdf2image python-dotenv
  2. Set ANTHROPIC_API_KEY in your environment
  3. Put scanned/photographed pages in a folder (jpg, png, webp) or a PDF
  4. Run: python registru.py --input ./registru.pdf --output registru.xlsx

Design notes:
  - Only Claude Sonnet is used (model="claude-sonnet-5"), sent the page image
    directly — no separate OCR pass. The pages are handwritten, and going
    straight to Sonnet's vision keeps a single model in the loop end to end.
  - Each extracted row carries its own "confidence" + "needs_review" fields
    so low-confidence handwriting reads are flagged for a human to check
    rather than silently trusted.
  - Page-level totals (as printed on the sheet) are compared against the sum
    of the extracted rows; a mismatch flags the whole page for manual review.
"""

import anthropic
import base64
import io
import json
import os
import argparse
from pathlib import Path
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from dotenv import load_dotenv

load_dotenv()

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}

MODEL = "claude-sonnet-5"

CONFIDENCE_LABELS = {"high": "Ridicată", "medium": "Medie", "low": "Scăzută"}

REGISTRU_SYSTEM_PROMPT = """You extract data from a Romanian "REGISTRU DE CASĂ" (cash book, cod 14-4-7A) page — a handwritten accounting ledger with columns, in order: Nr. crt. | Nr. act casă | Nr. anexă | Explicații | Încasări | Plăți.
Output ONLY a valid JSON object matching this exact schema — no markdown, no text outside the JSON.

SCHEMA:
{
  "page_info": {
    "unitatea": "string or null",
    "ziua": "string or null",
    "luna": "string or null",
    "anul": "string or null",
    "cont_casa": "string or null",
    "casier": "string or null",
    "sold_precedent": number or null,
    "report_pagina_precedenta": number or null,
    "de_reportat_pagina_urmatoare": number or null,
    "total_incasari": number or null,
    "total_plati": number or null
  },
  "rows": [
    {
      "nr_crt": "string or null",
      "nr_act_casa": "string or null",
      "nr_anexa": "string or null",
      "explicatii": "string or null",
      "incasari": number or null,
      "plati": number or null,
      "confidence": "high" | "medium" | "low",
      "needs_review": true or false,
      "review_note": "string or null"
    }
  ],
  "page_confidence": "high" | "medium" | "low"
}

RULES:
- The page may be photographed sideways or rotated — read it in its intended reading orientation regardless of how the image file is oriented.
- One entry in "rows" per line of the table, top to bottom, in the order they appear on the page. Include a row even if only one or two of its fields are filled in.
- Do NOT include the "De reportat pagina / TOTAL" summary line as a row — its values go in page_info.de_reportat_pagina_urmatoare / total_incasari / total_plati instead.
- Amounts are plain numbers (no currency symbols, no thousands separators, "." for decimals). Currency is always RON.
- Handwriting is often messy — read digits and letters carefully; never guess at an illegible character, use null for that field instead.
- confidence: "high" if every field on the row is clearly legible, "medium" if one field is uncertain, "low" if the row is largely illegible or ambiguous.
- needs_review: true whenever confidence is not "high", OR whenever a numeric field looks inconsistent with the row (wrong digit count, doesn't reconcile with neighboring values).
- review_note: a short note on what's uncertain (e.g. "digit could be 8 or 3"), or null when needs_review is false.
- page_confidence: your overall confidence for the whole page.
- If a field is not visible or not applicable, use null."""


def encode_pil_image(pil_img, quality: int = 90) -> tuple[str, str]:
    buf = io.BytesIO()
    pil_img.convert("RGB").save(buf, format="JPEG", quality=quality)
    return base64.standard_b64encode(buf.getvalue()).decode("utf-8"), "image/jpeg"


def encode_image_file(image_path: Path) -> tuple[str, str]:
    from PIL import Image
    with Image.open(image_path) as img:
        return encode_pil_image(img)


def _call_api(client: anthropic.Anthropic, image_b64: str, media_type: str) -> dict:
    response = client.messages.create(
        model=MODEL,
        max_tokens=4096,
        output_config={"effort": "medium"},
        system=REGISTRU_SYSTEM_PROMPT,
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": media_type, "data": image_b64},
                    },
                    {
                        "type": "text",
                        "text": "Extract all data from this Registru de casă page, following the schema exactly.",
                    },
                ],
            },
        ],
    )
    raw = response.content[0].text.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    return json.loads(raw.strip())


def extract_registru_page(client: anthropic.Anthropic, image_path: Path) -> dict:
    image_b64, media_type = encode_image_file(image_path)
    return _call_api(client, image_b64, media_type)


def extract_registru_page_from_pil(client: anthropic.Anthropic, pil_img) -> dict:
    image_b64, media_type = encode_pil_image(pil_img)
    return _call_api(client, image_b64, media_type)


def _fmt_date(page_info: dict) -> str:
    parts = [page_info.get("ziua"), page_info.get("luna"), page_info.get("anul")]
    parts = [str(p) for p in parts if p]
    return ".".join(parts) if parts else None


def style_header(cell, header_fill, header_font, center, border):
    cell.fill = header_fill
    cell.font = header_font
    cell.alignment = center
    cell.border = border


def set_col_widths(ws, widths):
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w


def build_excel(records: list[dict], output_path: str):
    wb = openpyxl.Workbook()

    header_fill = PatternFill("solid", start_color="2F5496")
    header_font = Font(bold=True, color="FFFFFF", name="Arial", size=10)
    cell_font   = Font(name="Arial", size=10)
    bold_font   = Font(bold=True, name="Arial", size=10)
    alt_fill    = PatternFill("solid", start_color="DCE6F1")
    low_fill    = PatternFill("solid", start_color="F8CBAD")
    medium_fill = PatternFill("solid", start_color="FFE699")
    mismatch_fill = PatternFill("solid", start_color="F8CBAD")
    border      = Border(
        bottom=Side(style="thin", color="BFBFBF"),
        right=Side(style="thin", color="BFBFBF"),
    )
    center = Alignment(horizontal="center", vertical="center")
    money  = '#,##0.00'

    # ── Sheet 1: Registru (all rows, flattened) ─────────────────────────────
    ws = wb.active
    ws.title = "Registru"
    ws.freeze_panes = "A2"
    ws.row_dimensions[1].height = 20

    headers = [
        "Fișier",
        "Pagină",
        "Nr. crt.",
        "Nr. act casă",
        "Nr. anexă",
        "Explicații",
        "Încasări",
        "Plăți",
        "Data",
        "Cont casă",
        "Încredere",
        "De verificat manual",
        "Observații",
    ]
    for col, h in enumerate(headers, 1):
        style_header(ws.cell(row=1, column=col, value=h), header_fill, header_font, center, border)
    set_col_widths(ws, [22, 8, 10, 14, 10, 40, 14, 14, 12, 14, 12, 18, 36])
    ws.auto_filter.ref = f"A1:{openpyxl.utils.get_column_letter(len(headers))}1"

    money_cols = {7, 8}
    row_idx = 2
    for rec in records:
        d = rec.get("data") or {}
        page_info = d.get("page_info") or {}
        date_str = _fmt_date(page_info)
        cont_casa = page_info.get("cont_casa")
        rows = d.get("rows") or []

        for r in rows:
            confidence = r.get("confidence") or "high"
            needs_review = bool(r.get("needs_review"))
            row_values = [
                rec.get("filename"),
                rec.get("page"),
                r.get("nr_crt"),
                r.get("nr_act_casa"),
                r.get("nr_anexa"),
                r.get("explicatii"),
                r.get("incasari"),
                r.get("plati"),
                date_str,
                cont_casa,
                CONFIDENCE_LABELS.get(confidence, confidence),
                "DA" if needs_review else "NU",
                r.get("review_note"),
            ]
            if confidence == "low" or needs_review:
                fill = low_fill
            elif confidence == "medium":
                fill = medium_fill
            else:
                fill = alt_fill if row_idx % 2 == 0 else None

            for col, val in enumerate(row_values, 1):
                cell = ws.cell(row=row_idx, column=col, value=val)
                cell.font = cell_font
                cell.border = border
                if fill:
                    cell.fill = fill
                if col in money_cols and isinstance(val, (int, float)):
                    cell.number_format = money
            row_idx += 1

    total_row = row_idx
    ws.cell(row=total_row, column=6, value="TOTAL").font = bold_font
    for col, col_letter in {7: "G", 8: "H"}.items():
        cell = ws.cell(row=total_row, column=col,
                       value=f"=SUM({col_letter}2:{col_letter}{total_row - 1})")
        cell.font = bold_font
        cell.number_format = money

    # ── Sheet 2: Rezumat pagini (per-page header info + reconciliation) ────
    ws2 = wb.create_sheet("Rezumat pagini")
    ws2.freeze_panes = "A2"
    ws2.row_dimensions[1].height = 20

    summary_headers = [
        "Fișier",
        "Pagină",
        "Unitatea",
        "Casier",
        "Cont casă",
        "Data",
        "Sold precedent",
        "Report pagina precedentă",
        "Total încasări (extras)",
        "Total încasări (calculat)",
        "Diferență încasări",
        "Total plăți (extras)",
        "Total plăți (calculat)",
        "Diferență plăți",
        "De reportat pagina următoare",
        "Încredere pagină",
        "Eroare"
    ]
    for col, h in enumerate(summary_headers, 1):
        style_header(ws2.cell(row=1, column=col, value=h), header_fill, header_font, center, border)
    set_col_widths(ws2, [22, 8, 24, 16, 14, 12, 16, 18, 18, 18, 16, 16, 18, 16, 20, 14, 30])
    ws2.auto_filter.ref = f"A1:{openpyxl.utils.get_column_letter(len(summary_headers))}1"

    summary_money_cols = {7, 8, 9, 10, 11, 12, 13, 14, 15}

    for row_idx2, rec in enumerate(records, 2):
        d = rec.get("data") or {}
        page_info = d.get("page_info") or {}
        rows = d.get("rows") or []
        err = rec.get("error", "")

        calc_incasari = sum(r.get("incasari") or 0 for r in rows)
        calc_plati = sum(r.get("plati") or 0 for r in rows)
        total_incasari = page_info.get("total_incasari")
        total_plati = page_info.get("total_plati")

        diff_incasari = (round(total_incasari - calc_incasari, 2)
                          if isinstance(total_incasari, (int, float)) else None)
        diff_plati = (round(total_plati - calc_plati, 2)
                      if isinstance(total_plati, (int, float)) else None)

        row_values = [
            rec.get("filename"),
            rec.get("page"),
            page_info.get("unitatea"),
            page_info.get("casier"),
            page_info.get("cont_casa"),
            _fmt_date(page_info),
            page_info.get("sold_precedent"),
            page_info.get("report_pagina_precedenta"),
            total_incasari,
            round(calc_incasari, 2) if rows else None,
            diff_incasari,
            total_plati,
            round(calc_plati, 2) if rows else None,
            diff_plati,
            page_info.get("de_reportat_pagina_urmatoare"),
            CONFIDENCE_LABELS.get(d.get("page_confidence"), d.get("page_confidence")),
            err,
        ]

        mismatch = (diff_incasari not in (None, 0)) or (diff_plati not in (None, 0))
        fill = mismatch_fill if mismatch else (alt_fill if row_idx2 % 2 == 0 else None)

        for col, val in enumerate(row_values, 1):
            cell = ws2.cell(row=row_idx2, column=col, value=val)
            cell.font = cell_font
            cell.border = border
            if fill:
                cell.fill = fill
            if col in summary_money_cols and isinstance(val, (int, float)):
                cell.number_format = money

    wb.save(output_path)
    print(f"\n✅ Saved → {output_path}")
    total_rows = sum(len(rec.get("data", {}).get("rows") or []) for rec in records)
    flagged = sum(
        1 for rec in records for r in (rec.get("data", {}).get("rows") or [])
        if r.get("needs_review") or (r.get("confidence") not in (None, "high"))
    )
    print(f"   {len(records)} page(s), {total_rows} line(s), {flagged} flagged for manual review")


def iter_inputs(input_path: Path):
    """Yield (label, filename, page, image_path_or_None, pil_img_or_None) for each page."""
    if input_path.is_dir():
        images = [f for f in sorted(input_path.iterdir())
                  if f.suffix.lower() in SUPPORTED_EXTENSIONS]
        if not images:
            print(f"No supported images found in {input_path}")
            return
        print(f"Found {len(images)} page image(s). Processing...\n")
        for img_path in images:
            yield img_path.name, img_path.name, None, img_path, None
    elif input_path.suffix.lower() == ".pdf":
        try:
            from pdf2image import convert_from_path
        except ImportError:
            print("pdf2image is not installed.")
            print("Install with:  pip install pdf2image")
            print("Also requires poppler — on macOS: brew install poppler")
            return
        pages = convert_from_path(str(input_path), dpi=200)
        print(f"Found {len(pages)} page(s) in '{input_path.name}'. Processing...\n")
        for n, pil_img in enumerate(pages, 1):
            yield f"{input_path.name} — page {n}", input_path.name, n, None, pil_img
    else:
        print(f"Unsupported input: {input_path}  (pass a folder or a .pdf file)")


def main():
    parser = argparse.ArgumentParser(description="Registru de casă extractor via Claude Sonnet vision")
    parser.add_argument("--input", required=True, help="Folder with page images, or a PDF file")
    parser.add_argument("--output", default="output files/registru.xlsx", help="Output Excel filename")
    parser.add_argument("--skip-errors", action="store_true", help="Continue on parse failures")
    args = parser.parse_args()

    output = args.output
    if not os.path.dirname(output):
        output = os.path.join("output files", output)

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise EnvironmentError("Set ANTHROPIC_API_KEY environment variable first.")

    client = anthropic.Anthropic(api_key=api_key)

    input_path = Path(args.input)
    inputs = list(iter_inputs(input_path))
    if not inputs:
        return

    records = []
    total = len(inputs)

    for i, (label, filename, page, img_path, pil_img) in enumerate(inputs, 1):
        print(f"[{i}/{total}] {label} ... ", end="", flush=True)
        try:
            data = (extract_registru_page_from_pil(client, pil_img) if pil_img is not None
                    else extract_registru_page(client, img_path))
            records.append({"filename": filename, "page": page, "data": data, "error": ""})
            n_rows = len(data.get("rows") or [])
            n_flagged = sum(1 for r in (data.get("rows") or []) if r.get("needs_review"))
            flag_note = f", {n_flagged} flagged" if n_flagged else ""
            print(f"✓  {n_rows} row(s){flag_note}")
        except Exception as e:
            print(f"✗  ERROR: {e}")
            records.append({"filename": filename, "page": page, "data": {}, "error": str(e)})
            if not args.skip_errors:
                print("Stopping. Use --skip-errors to continue past failures.")
                break

    if records:
        build_excel(records, output)


if __name__ == "__main__":
    main()

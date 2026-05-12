"""
Generate bale barcodes for `bale_barcodes_master`: mobile-friendly Code 128 images
and MySQL rows. Reuses DB helpers from barcode_generator.py.
"""

from __future__ import annotations

import argparse
import csv
import io
import math
import os
import random
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

import qrcode
from mysql.connector import Error
from mysql.connector.errors import IntegrityError
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

try:
    from barcode_generator import get_db_connection, get_downloads_folder, to_base36
except ModuleNotFoundError:
    from b2b_barcode_generator import get_db_connection, get_downloads_folder, to_base36

PDF_PAGE_SIZE = A4
PDF_MARGIN = 36
PDF_COLUMNS = 3
# PDF draws each composite PNG (square QR + burned-in caption strip) at this width.
PDF_QR_SIZE = 90
PDF_ROW_TOP_PAD = 6
PDF_ROW_BOTTOM_PAD = 10
# Raster layout: captions are part of each PNG so they always sit under the QR when scaled into the PDF.
PNG_COMPOSITE_QR_SIDE = 280
PNG_COMPOSITE_CAPTION = 54
PNG_COMPOSITE_SIDE = PNG_COMPOSITE_QR_SIDE + PNG_COMPOSITE_CAPTION
# Fixed aspect → each grid row height in pt (square QR area + caption area, scaled uniformly).
PDF_COMPOSITE_HEIGHT_PT = PDF_QR_SIZE * (PNG_COMPOSITE_SIDE / PNG_COMPOSITE_QR_SIDE)
PDF_CELL_HEIGHT = PDF_ROW_TOP_PAD + PDF_COMPOSITE_HEIGHT_PT + PDF_ROW_BOTTOM_PAD


def build_barcode_value(
    value_prefix: str,
    serial_no: int,
    *,
    mode: str,
    serial_width: int,
) -> str:
    if mode == "serial":
        return f"{value_prefix}{serial_no:0{serial_width}d}"
    if mode == "token":
        unique_id = to_base36(random.randint(0, (36**5) - 1)).zfill(5)
        return f"{value_prefix}{unique_id}" if value_prefix else unique_id
    raise ValueError(f"Unknown value mode: {mode}")


def qr_payload(barcode_value: str, barcode_id: Optional[str] = None) -> str:
    """Data encoded inside the QR. Includes DB id when known (after insert)."""
    if barcode_id:
        return f"{barcode_value}|{barcode_id}"
    return barcode_value


def _pil_sans_font(size_px: int) -> ImageFont.ImageFont:
    _candidates = [
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/Library/Fonts/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    windir = os.environ.get("WINDIR")
    if windir:
        _candidates.append(os.path.join(windir, "Fonts", "arial.ttf"))
    for path in _candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size_px)
            except OSError:
                continue
    return ImageFont.load_default()


def _composite_qr_with_caption(qr_rgb: Image.Image, barcode_value: str) -> Image.Image:
    """Paste QR square and draw the bale QR id (barcode_value) centered under modules."""
    side = PNG_COMPOSITE_QR_SIDE
    stripe = PNG_COMPOSITE_CAPTION
    q = qr_rgb.convert("RGB").resize((side, side), Image.Resampling.NEAREST)
    out = Image.new("RGB", (side, side + stripe), "white")
    out.paste(q, (0, 0))
    draw = ImageDraw.Draw(out)
    font_px = max(13, stripe // 4)
    font = _pil_sans_font(font_px)
    cx = side / 2
    draw.text(
        (cx, float(side + stripe / 2)),
        str(barcode_value),
        fill="black",
        font=font,
        anchor="mm",
    )
    return out


def build_composite_png_bytes(
    barcode_value: str,
    barcode_id: Optional[str] = None,
) -> bytes:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=4,
    )
    qr.add_data(qr_payload(barcode_value, barcode_id))
    qr.make(fit=True)
    raw = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    composite = _composite_qr_with_caption(raw, barcode_value)
    buf = io.BytesIO()
    composite.save(buf, format="PNG")
    return buf.getvalue()


def render_code128_png(
    barcode_value: str,
    output_dir: str,
    barcode_id: Optional[str] = None,
) -> str:
    os.makedirs(output_dir, exist_ok=True)
    base_name = f"bale_barcode_{barcode_value}"
    path = os.path.join(output_dir, base_name + ".png")
    Path(path).write_bytes(build_composite_png_bytes(barcode_value, barcode_id))
    return path


def create_barcode_pdf(
    records: List[dict],
    output_dir: str,
    pdf_filename: Optional[str] = None,
) -> str:
    if not records:
        raise ValueError("No barcode records available for PDF generation.")

    if pdf_filename is None:
        timestamp = datetime.now().strftime("%y%m%d_%H%M%S")
        pdf_filename = f"bale_barcodes_{timestamp}.pdf"

    pdf_path = os.path.join(output_dir, pdf_filename)
    page_width, page_height = PDF_PAGE_SIZE
    usable_width = page_width - (2 * PDF_MARGIN)
    usable_height = page_height - (2 * PDF_MARGIN)
    rows_per_page = max(1, math.floor(usable_height / PDF_CELL_HEIGHT))
    slots_per_page = rows_per_page * PDF_COLUMNS
    column_width = usable_width / PDF_COLUMNS

    pdf = canvas.Canvas(pdf_path, pagesize=PDF_PAGE_SIZE)

    for index, record in enumerate(records):
        if index > 0 and index % slots_per_page == 0:
            pdf.showPage()

        local_index = index % slots_per_page
        column = local_index % PDF_COLUMNS
        row = local_index // PDF_COLUMNS

        cell_top_y = page_height - PDF_MARGIN - (row * PDF_CELL_HEIGHT)
        img_top_y = cell_top_y - PDF_ROW_TOP_PAD
        img_ll_y = img_top_y - PDF_COMPOSITE_HEIGHT_PT

        x = PDF_MARGIN + (column * column_width) + (
            (column_width - PDF_QR_SIZE) / 2
        )

        png_bytes = record.get("png_bytes")
        reader: ImageReader
        if png_bytes:
            reader = ImageReader(io.BytesIO(png_bytes))
        elif record.get("png_path"):
            reader = ImageReader(record["png_path"])
        else:
            raise ValueError("Record needs png_bytes or png_path for PDF raster.")

        pdf.drawImage(
            reader,
            x,
            img_ll_y,
            width=PDF_QR_SIZE,
            height=PDF_COMPOSITE_HEIGHT_PT,
            preserveAspectRatio=True,
            anchor="sw",
        )

    pdf.save()
    return pdf_path


def get_next_serial_start(cursor, barcode_prefix: str) -> int:
    cursor.execute(
        """
        SELECT COALESCE(MAX(serial_no), 0)
        FROM bale_barcodes_master
        WHERE barcode_prefix = %s
        FOR UPDATE
        """,
        (barcode_prefix,),
    )
    row = cursor.fetchone()
    max_serial = int(row[0]) if row and row[0] is not None else 0
    return max_serial + 1


def insert_bale_row(
    cursor,
    *,
    barcode_value: str,
    barcode_prefix: str,
    serial_no: int,
    generated_by: str,
) -> int:
    insert_sql = """
        INSERT INTO bale_barcodes_master
        (barcode_value, barcode_prefix, serial_no, barcode_status,
         generated_at, generated_by, used_at, used_in_ledger_id, remarks)
        VALUES (%s, %s, %s, 'AVAILABLE', NOW(), %s, NULL, NULL, NULL)
    """
    cursor.execute(
        insert_sql,
        (barcode_value, barcode_prefix, serial_no, generated_by),
    )
    return cursor.lastrowid


def _fetch_barcode_pk(cursor, barcode_value: str) -> Optional[int]:
    for col in ("barcode_id", "id"):
        try:
            cursor.execute(
                f"SELECT {col} FROM bale_barcodes_master "
                "WHERE barcode_value = %s LIMIT 1",
                (barcode_value,),
            )
        except Error:
            continue
        row = cursor.fetchone()
        if row and row[0] is not None:
            return int(row[0])
    return None


def _load_barcode_id_map_from_csv(csv_path: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    with open(csv_path, newline="", encoding="utf-8") as f:
        r = csv.DictReader(f)
        for row in r:
            val = (row.get("barcode_value") or "").strip()
            bid = (row.get("barcode_id") or "").strip()
            if val and bid:
                mapping[val] = bid
    return mapping


def repair_existing_qr_pngs(
    output_dir: str,
    *,
    csv_path: Optional[str] = None,
) -> tuple[int, list[str], List[dict]]:
    """
    Overwrite bale_barcode_<value>.png files in output_dir with QRs that encode
    barcode_value|barcode_id. Resolves ids from csv_path or bale_barcodes_master.
    Returns (count, errors, records) for optional PDF rebuild (same shape as generate).
    """
    errors: list[str] = []
    done = 0
    records: List[dict] = []
    prefix = "bale_barcode_"
    paths = sorted(Path(output_dir).glob(f"{prefix}*.png"))
    if not paths:
        return 0, ["No matching PNG files found."], []

    id_by_value: Optional[dict[str, str]] = None
    if csv_path:
        id_by_value = _load_barcode_id_map_from_csv(csv_path)

    connection = None
    cursor = None
    if id_by_value is None:
        try:
            connection = get_db_connection()
            cursor = connection.cursor()
        except Error as e:
            return 0, [f"Database error (use --repair-csv or fix DB): {e}"], []

    try:
        for p in paths:
            stem = p.stem
            if not stem.startswith(prefix):
                continue
            barcode_value = stem[len(prefix) :]
            bid: Optional[str] = None
            if id_by_value is not None:
                bid = id_by_value.get(barcode_value)
                if bid is None:
                    errors.append(f"No barcode_id mapping for {barcode_value} ({p})")
                    continue
            else:
                assert cursor is not None
                pk = _fetch_barcode_pk(cursor, barcode_value)
                if pk is None:
                    errors.append(f"No DB row for barcode_value={barcode_value} ({p})")
                    continue
                bid = str(pk)
            path = render_code128_png(barcode_value, output_dir, barcode_id=bid)
            done += 1
            records.append(
                {
                    "barcode_id": bid,
                    "serial_no": 0,
                    "barcode_value": barcode_value,
                    "png_path": path,
                }
            )
        return done, errors, records
    finally:
        if cursor:
            cursor.close()
        if connection and connection.is_connected():
            connection.close()


def generate_bale_barcodes(
    *,
    count: int,
    barcode_prefix: str,
    value_prefix: str,
    value_mode: str,
    serial_width: int,
    generated_by: str,
    output_dir: str,
    dry_run: bool,
    dry_run_images: bool,
    write_pdf: bool,
    pdf_filename: Optional[str],
    write_csv: bool,
    save_png: bool,
) -> Tuple[List[dict], List[str]]:
    """
    Insert `count` rows and optionally write PNGs. Returns (records, png_paths).
    Each record: barcode_id (if known), serial_no, barcode_value, png_path,
    and optional png_bytes when save_png is False (for PDF embedding only).
    """
    records: List[dict] = []
    png_paths: List[str] = []

    connection = None
    cursor = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()

        if dry_run:
            cursor.execute(
                """
                SELECT COALESCE(MAX(serial_no), 0)
                FROM bale_barcodes_master
                WHERE barcode_prefix = %s
                """,
                (barcode_prefix,),
            )
            row = cursor.fetchone()
            max_serial = int(row[0]) if row and row[0] is not None else 0
            start_serial = max_serial + 1
            cursor.close()
            cursor = None
            connection.close()
            connection = None

            for i in range(count):
                serial_no = start_serial + i
                if value_mode == "token":
                    barcode_value = build_barcode_value(
                        value_prefix, serial_no, mode="token", serial_width=serial_width
                    )
                else:
                    barcode_value = build_barcode_value(
                        value_prefix, serial_no, mode="serial", serial_width=serial_width
                    )
                path = ""
                blob: Optional[bytes] = None
                if dry_run_images:
                    if save_png:
                        path = render_code128_png(
                            barcode_value, output_dir, barcode_id=None
                        )
                        png_paths.append(path)
                    else:
                        blob = build_composite_png_bytes(barcode_value, None)
                records.append(
                    {
                        "barcode_id": "",
                        "serial_no": serial_no,
                        "barcode_value": barcode_value,
                        "png_path": path,
                        **({"png_bytes": blob} if blob is not None else {}),
                    }
                )
                print(f"[dry-run] would insert serial={serial_no} value={barcode_value}")
            if write_pdf and dry_run_images:
                pdf_path = create_barcode_pdf(records, output_dir, pdf_filename)
                print(f"Wrote PDF sheet: {pdf_path}")
            return records, png_paths

        connection.start_transaction()
        start_serial = get_next_serial_start(cursor, barcode_prefix)

        for i in range(count):
            max_attempts = 15
            attempt = 0
            inserted_id: Optional[int] = None
            serial_no = start_serial + i
            while attempt < max_attempts:
                attempt += 1
                if value_mode == "token":
                    barcode_value = build_barcode_value(
                        value_prefix, serial_no, mode="token", serial_width=serial_width
                    )
                else:
                    barcode_value = build_barcode_value(
                        value_prefix, serial_no, mode="serial", serial_width=serial_width
                    )
                try:
                    inserted_id = insert_bale_row(
                        cursor,
                        barcode_value=barcode_value,
                        barcode_prefix=barcode_prefix,
                        serial_no=serial_no,
                        generated_by=generated_by,
                    )
                    break
                except IntegrityError:
                    if value_mode != "token":
                        raise
                    # Rare collision on barcode_value for token mode; regenerate token.
                    continue

            if inserted_id is None:
                raise RuntimeError(
                    "Could not insert bale barcode after retries (duplicate barcode_value)."
                )

            rec: dict
            if save_png:
                path = render_code128_png(
                    barcode_value, output_dir, barcode_id=str(inserted_id)
                )
                png_paths.append(path)
                rec = {
                    "barcode_id": str(inserted_id),
                    "serial_no": serial_no,
                    "barcode_value": barcode_value,
                    "png_path": path,
                }
            else:
                rec = {
                    "barcode_id": str(inserted_id),
                    "serial_no": serial_no,
                    "barcode_value": barcode_value,
                    "png_path": "",
                    "png_bytes": build_composite_png_bytes(
                        barcode_value, str(inserted_id)
                    ),
                }
            records.append(rec)
            print(f"Inserted id={inserted_id} serial={serial_no} value={barcode_value}")

        connection.commit()

        if write_csv and records:
            ts = datetime.now().strftime("%y%m%d_%H%M%S")
            csv_path = os.path.join(output_dir, f"bale_barcodes_{ts}.csv")
            fieldnames = ["barcode_id", "serial_no", "barcode_value", "png_path"]
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=fieldnames)
                w.writeheader()
                for r in records:
                    w.writerow(
                        {
                            "barcode_id": r["barcode_id"],
                            "serial_no": r["serial_no"],
                            "barcode_value": r["barcode_value"],
                            "png_path": r["png_path"],
                        }
                    )
            print(f"Wrote mapping CSV: {csv_path}")

        if write_pdf and records:
            pdf_path = create_barcode_pdf(records, output_dir, pdf_filename)
            print(f"Wrote PDF sheet: {pdf_path}")

        return records, png_paths

    except Error as e:
        if connection:
            connection.rollback()
        print(f"Database error: {e}", file=sys.stderr)
        raise
    finally:
        if cursor:
            cursor.close()
        if connection and connection.is_connected():
            connection.close()


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Generate bale barcodes (Code 128) and optional DB rows in bale_barcodes_master."
    )
    p.add_argument("--count", type=int, default=1, help="Number of barcodes to generate.")
    p.add_argument(
        "--barcode-prefix",
        default="BAL",
        help="DB column barcode_prefix (e.g. BAL).",
    )
    p.add_argument(
        "--value-prefix",
        default="OSGBAL",
        help="Bale QR id prefix (e.g. OSGBAL → OSGBAL00001 with serial width 5).",
    )
    p.add_argument(
        "--value-mode",
        choices=("serial", "token"),
        default="serial",
        help="serial: value_prefix + zero-padded serial; token: value_prefix + random base36 (unique scan payload).",
    )
    p.add_argument(
        "--serial-width",
        type=int,
        default=5,
        help="Zero-pad width for serial mode (default 5 → OSGBALxxxxx).",
    )
    p.add_argument(
        "--generated-by",
        default="system",
        help="Value for generated_by column.",
    )
    p.add_argument(
        "--output-dir",
        default=None,
        help="Directory for PNG (and CSV). Defaults to Downloads.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not INSERT; still reads next serial from DB and prints planned rows.",
    )
    p.add_argument(
        "--dry-run-images",
        action="store_true",
        help="With --dry-run, also write PNG previews (default dry-run is print-only).",
    )
    p.add_argument(
        "--csv",
        action="store_true",
        help="Write bale_barcodes_<timestamp>.csv mapping in output dir (skipped in dry-run).",
    )
    p.add_argument(
        "--pdf",
        action="store_true",
        help=(
            "Write one PDF with all QRs on a single page (A4 width, tall page; 3 columns; "
            "bale QR id drawn under each QR on the image)."
        ),
    )
    p.add_argument(
        "--pdf-filename",
        default=None,
        help="Optional custom PDF filename.",
    )
    p.add_argument(
        "--no-png",
        action="store_true",
        help=(
            "Do not save per-barcode PNG files under --output-dir. "
            "Build images in memory only; use with --pdf to get one sheet PDF (CSV png_path column will be empty)."
        ),
    )
    p.add_argument(
        "--repair-pngs",
        action="store_true",
        help=(
            "Re-encode existing bale_barcode_*.png in --output-dir with payload "
            "barcode_value|barcode_id (does not INSERT rows)."
        ),
    )
    p.add_argument(
        "--repair-csv",
        default=None,
        metavar="PATH",
        help=(
            "With --repair-pngs, read barcode_id + barcode_value from this CSV "
            "(same columns as emitted by --csv). If omitted, ids are loaded from DB."
        ),
    )
    p.add_argument(
        "--repair-pdf",
        action="store_true",
        help=(
            "With --repair-pngs, also write a PDF sheet (uses --pdf-filename or a "
            "default name) from the repaired PNGs."
        ),
    )
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if args.count < 1:
        print("--count must be >= 1", file=sys.stderr)
        return 2

    output_dir = args.output_dir or get_downloads_folder()
    Path(output_dir).mkdir(parents=True, exist_ok=True)

    dry_run_images = bool(args.dry_run_images)
    if dry_run_images and not args.dry_run:
        print(
            "Warning: --dry-run-images only applies with --dry-run; ignoring.",
            file=sys.stderr,
        )
        dry_run_images = False

    if args.repair_pngs:
        done, errs, rep_records = repair_existing_qr_pngs(
            output_dir, csv_path=args.repair_csv
        )
        print(f"Repaired {done} QR PNG file(s).")
        for msg in errs:
            print(msg, file=sys.stderr)
        if args.repair_pdf and rep_records:
            pdf_name = args.pdf_filename
            if pdf_name is None:
                pdf_name = f"bale_qr_repaired_{datetime.now().strftime('%y%m%d_%H%M%S')}.pdf"
            pdf_path = create_barcode_pdf(rep_records, output_dir, pdf_name)
            print(f"Wrote PDF sheet: {pdf_path}")
        elif args.repair_pdf and not rep_records:
            print("No PDF written (no repaired records).", file=sys.stderr)
        return 1 if done == 0 and errs else 0

    if args.pdf and args.dry_run and not dry_run_images:
        print(
            "Warning: --pdf with --dry-run needs --dry-run-images; enabling preview images.",
            file=sys.stderr,
        )
        dry_run_images = True

    if args.no_png and not args.pdf:
        print(
            "Warning: --no-png without --pdf: no barcode image files will be written; "
            "you will still get DB rows (and CSV if requested). "
            "Add --pdf to produce one PDF.",
            file=sys.stderr,
        )

    generate_bale_barcodes(
        count=args.count,
        barcode_prefix=args.barcode_prefix,
        value_prefix=args.value_prefix,
        value_mode=args.value_mode,
        serial_width=args.serial_width,
        generated_by=args.generated_by,
        output_dir=output_dir,
        dry_run=args.dry_run,
        dry_run_images=dry_run_images,
        write_pdf=args.pdf,
        pdf_filename=args.pdf_filename,
        write_csv=args.csv,
        save_png=not args.no_png,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
